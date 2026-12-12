"""架构图 HTML 生成：读 _render.json，输出 docs/智慧大脑-完整架构图.html（单文件自包含）。

用法（在任意目录）：
    python docs/架构清单/normalize.py   # 先生成 _render.json
    python docs/架构清单/gen_html.py    # 再生成 HTML

只读 _render.json、只写 HTML，不改任何生产代码。
"""
import json, os

D = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(D, "..", "智慧大脑-完整架构图.html")
data = json.load(open(os.path.join(D, "_render.json"), encoding="utf-8"))
DATA_JSON = json.dumps(data, ensure_ascii=False)

TPL = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>智慧大脑 · 完整架构图（可点击）</title>
<style>
:root{
  --bg:#f5f7fb;--card:#fff;--ink:#1f2937;--muted:#6b7280;--line:#e5e7eb;
  --L1:#7c3aed;--L2:#4d7cfe;--L3:#0ea5e9;--L4:#10b981;--L5:#f59e0b;--L6:#ef4444;--api:#d97706;
  --bad:#dc2626;--badbg:#fdeaea;--ok:#16a34a;--okbg:#e9f9ef;--warn:#d97706;--warnbg:#fdf3e4;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
header{padding:16px 22px 10px}
header h1{margin:0 0 4px;font-size:21px;font-weight:700}
header .sub{color:var(--muted);font-size:13px}
.toolbar{position:sticky;top:0;z-index:20;display:flex;flex-wrap:wrap;gap:8px;align-items:center;
  padding:10px 22px;background:rgba(245,247,251,.96);border-bottom:1px solid var(--line);backdrop-filter:blur(4px)}
.toolbar input{flex:0 0 220px;padding:7px 11px;border:1px solid var(--line);border-radius:8px;font-size:14px;outline:none}
.toolbar input:focus{border-color:var(--L2)}
.tbtn{padding:6px 12px;border:1px solid var(--line);background:#fff;border-radius:8px;cursor:pointer;font-size:13px;color:var(--ink)}
.tbtn:hover{border-color:var(--L2)}
.tbtn.on{background:var(--L2);color:#fff;border-color:var(--L2)}
.legend{display:flex;gap:10px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin-left:auto}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:4px;vertical-align:middle}
main{display:flex;align-items:flex-start;gap:14px;padding:14px 22px 40px}
#canvasWrap{flex:1;min-width:0;overflow:auto;max-height:calc(100vh - 150px);border:1px solid var(--line);border-radius:12px;background:#fafbfe}
#canvas{transform-origin:top left;padding:14px;min-width:980px}
.layer{border:2px solid;border-radius:14px;margin-bottom:16px;background:#fff;overflow:hidden}
.layer-head{display:flex;align-items:center;gap:10px;padding:10px 16px;color:#fff;font-weight:700;font-size:15px}
.layer-head .st{margin-left:auto;font-weight:400;font-size:12px;opacity:.92}
.mods{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:10px;padding:14px}
.mod{border:1px solid var(--line);border-radius:10px;background:#fbfcff;overflow:hidden;transition:.12s}
.mod:hover{border-color:var(--L2);box-shadow:0 2px 8px rgba(77,124,254,.12)}
.mod-head{padding:9px 12px;cursor:pointer;display:flex;flex-direction:column;gap:2px}
.mod-head .nm{font-weight:600;font-size:13.5px}
.mod-head .rs{font-size:11.5px;color:var(--muted);line-height:1.35}
.mod-head .ct{font-size:11px;color:var(--L2)}
.files{display:none;border-top:1px dashed var(--line);padding:6px 8px 10px}
.mod.open .files{display:block}
.file{padding:3px 4px}
.file summary{cursor:pointer;font-size:12px;color:#334155;font-family:ui-monospace,Consolas,monospace;word-break:break-all;list-style:none;padding:2px 0}
.file summary::-webkit-details-marker{display:none}
.file summary::before{content:"▸ ";color:var(--muted)}
.file[open] summary::before{content:"▾ "}
.syms{margin:3px 0 6px 12px;display:flex;flex-direction:column;gap:1px}
.sym{display:flex;gap:6px;align-items:baseline;font-size:11.5px;padding:1px 4px;border-radius:4px;cursor:pointer;border-left:2px solid transparent}
.sym:hover{background:#eef3ff}
.sym .fn{font-family:ui-monospace,Consolas,monospace;color:#1e293b}
.sym .ln{color:#94a3b8}
.sym.unwired{border-left-color:var(--bad);background:#fff5f5}
.sym.unwired .fn{color:var(--bad)}
.badge{font-size:9.5px;font-weight:600;padding:0 5px;border-radius:999px;white-space:nowrap}
.b-ok{background:var(--okbg);color:var(--ok)}
.b-un{background:var(--badbg);color:var(--bad)}
.panel{border-top:1px solid var(--line);background:#fcfcfd}
.panel summary{cursor:pointer;padding:7px 14px;font-size:12px;color:var(--muted);font-weight:600;list-style:none}
.panel summary::-webkit-details-marker{display:none}
.panel .pl{padding:2px 14px 10px;font-size:11.5px;font-family:ui-monospace,Consolas,monospace;line-height:1.5}
.panel .pl .u{color:var(--bad)}
.panel .pl .e{color:#475569}
.panel .pl .vd{color:#1d4ed8}
aside#detail{flex:0 0 360px;width:360px;position:sticky;top:150px;align-self:flex-start;
  border:1px solid var(--line);border-radius:12px;background:#fff;padding:14px 16px;max-height:calc(100vh - 170px);overflow:auto}
#detail h3{margin:0 0 4px;font-size:15px;word-break:break-all}
#detail .dhub{color:var(--muted);font-size:12px;margin-bottom:10px}
#detail .sec{margin:10px 0}
#detail .sec .lb{font-size:11px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.4px;margin-bottom:3px}
#detail .sec .val{font-size:13px;line-height:1.5}
#detail .edge{font-size:11.5px;font-family:ui-monospace,Consolas,monospace;padding:3px 0;border-bottom:1px dashed var(--line);color:#334155;word-break:break-all}
#detail .edge .ar{color:var(--L2);font-weight:700}
#detail .empty{color:var(--muted);font-size:13px;padding-top:30px;text-align:center}
.hit{background:#fff7cc !important;box-shadow:0 0 0 2px #f5d90a inset}
body.uw-only .sym:not(.unwired){display:none}
body.uw-only .file{display:block}
body.uw-only .mod .files{display:block}
@media(max-width:900px){main{flex-direction:column}aside#detail{width:100%;flex:auto;position:static}}
</style>
</head>
<body>
<header>
  <h1>智慧大脑 · 完整架构图</h1>
  <div class="sub">六层（L1–L6）+ app-api 跨仓 · 源码审计生成 · 数据日期 /*__DATE__*/ · 每条节点带 file:行号证据 · 点节点看右边栏详情</div>
</header>
<div class="toolbar">
  <input id="search" placeholder="搜索 模块/文件/函数…">
  <button class="tbtn" id="btnUnwired">只看未接线</button>
  <button class="tbtn" id="btnExpand">展开全部文件</button>
  <button class="tbtn" id="btnCollapse">折叠全部</button>
  <button class="tbtn" id="zOut">－</button>
  <span id="zTxt" style="font-size:12px;color:var(--muted)">100%</span>
  <button class="tbtn" id="zIn">＋</button>
  <div class="legend" id="legend"></div>
</div>
<main>
  <div id="canvasWrap"><div id="canvas"></div></div>
  <aside id="detail"><div class="empty">← 点击任意 模块 / 文件 / 函数<br>查看职责、位置与调用关系</div></aside>
</main>

<script>
const DATA = /*__DATA__*/null;
const LCOLOR = {L1:'#7c3aed',L2:'#4d7cfe',L3:'#0ea5e9',L4:'#10b981',L5:'#f59e0b',L6:'#ef4444','app-api':'#d97706'};
const canvas = document.getElementById('canvas');
const detail = document.getElementById('detail');
let scale = 1;

function esc(s){return (s==null?'':String(s)).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function shortPath(p){ p=p||''; const parts=p.split('/'); return parts.slice(-2).join('/'); }

DATA.layers.forEach(L=>{
  const color = LCOLOR[L.id]||'#64748b';
  const sec = document.createElement('section');
  sec.className='layer'; sec.style.borderColor=color;
  const nmod=L.modules.length, nfile=L.modules.reduce((a,m)=>a+m.files.length,0), nsym=L.modules.reduce((a,m)=>a+m.files.reduce((b,f)=>b+f.symbols.length,0),0);
  let h = `<div class="layer-head" style="background:${color}"><span>${esc(L.title)}</span>
    <span class="st">${nmod} 模块 · ${nfile} 文件 · ${nsym} 符号 · ${L.edges.length} 边 · ${L.unwired.length} 未接线</span></div>
    <div class="mods">`;
  L.modules.forEach(m=>{
    const wiredCnt = m.files.reduce((a,f)=>a+f.symbols.filter(s=>s.wired).length,0);
    const unwCnt = m.files.reduce((a,f)=>a+f.symbols.filter(s=>!s.wired).length,0);
    h += `<div class="mod" data-layer="${L.id}">
      <div class="mod-head" data-role="mod">
        <span class="nm">${esc(m.name)}</span>
        <span class="rs">${esc(m.responsibility||'')}</span>
        <span class="ct">${m.files.length} 文件 · ${wiredCnt+unwCnt} 符号${unwCnt?' · <b style="color:var(--bad)">'+unwCnt+'未接线</b>':''}</span>
      </div>
      <div class="files">`;
    m.files.forEach(f=>{
      h += `<details class="file"><summary data-role="file" data-path="${esc(f.path)}">${esc(shortPath(f.path))}</summary><div class="syms">`;
      f.symbols.forEach(s=>{
        h += `<div class="sym ${s.wired?'':'unwired'}" data-role="sym" data-name="${esc(s.name)}" data-line="${s.line||''}" data-path="${esc(f.path)}" data-wired="${s.wired}" data-resp="${esc(s.responsibility||'')}" data-kind="${esc(s.kind||'')}">
          <span class="fn">${esc(s.name)}</span>${s.line?`<span class="ln">:${s.line}</span>`:''}
          ${s.wired?'':'<span class="badge b-un">未接线</span>'}</div>`;
      });
      if(!f.symbols.length) h+=`<div style="font-size:11px;color:var(--muted);padding:2px 4px">（无公开符号）</div>`;
      h += `</div></details>`;
    });
    h += `</div></div>`;
  });
  h += `</div>`;
  if(L.edges.length){
    h += `<details class="panel"><summary>本层调用边（${L.edges.length} 条）· 点开查看 from → to</summary><div class="pl">`;
    h += L.edges.map(e=>`<div class="e">${esc(e.from)} <span style="color:var(--L2)">→</span> ${esc(e.to)} <span style="color:#94a3b8">｜${esc(e.evidence||e.kind)}</span></div>`).join('');
    h += `</div></details>`;
  }
  if(L.unwired.length){
    h += `<details class="panel"><summary>未接线清单（${L.unwired.length} 项）</summary><div class="pl">`;
    h += L.unwired.map(u=>`<div class="u">⚠ ${esc(u.symbol)} <span style="color:#94a3b8">｜${esc(u.location)}</span> ｜${esc(u.reason)}${u.flag?' ｜flag='+esc(u.flag):''}</div>`).join('');
    h += `</div></details>`;
  }
  if(L.verified.length){
    h += `<details class="panel"><summary>已核实项（${L.verified.length} 项，上一轮“未核实”结论）</summary><div class="pl">`;
    h += L.verified.map(v=>`<div class="vd">✓ ${esc(v.item)}：<span style="color:#334155">${esc(v.conclusion)}</span></div>`).join('');
    h += `</div></details>`;
  }
  sec.innerHTML = h;
  canvas.appendChild(sec);
});

document.getElementById('legend').innerHTML = DATA.layers.map(L=>`<span><i style="background:${LCOLOR[L.id]||'#64748b'}"></i>${esc(L.id)}</span>`).join('');

canvas.addEventListener('click', e=>{
  const modHead = e.target.closest('.mod-head');
  if(modHead){ modHead.parentElement.classList.toggle('open'); showDetail(modHead.parentElement, 'mod'); return; }
  const summ = e.target.closest('summary[data-role="file"]');
  const sym = e.target.closest('.sym');
  if(sym){ showDetail(sym, 'sym'); return; }
  if(summ){ showDetail(summ, 'file'); return; }
});

function findLayerOf(el){
  const s = el.closest('.layer'); if(!s) return null;
  const title = s.querySelector('.layer-head span').textContent;
  return DATA.layers.find(L=>L.title===title);
}
function h3(t,sub){return `<h3>${esc(t)}</h3><div class="dhub">${esc(sub)}</div>`;}
function sec(lb,val){return `<div class="sec"><div class="lb">${esc(lb)}</div><div class="val">${val}</div></div>`;}
function edgeList(L, key, paths){
  const hit = L.edges.filter(e=> [key,...paths].some(k=>k && ((e.from||'').includes(k)||(e.to||'').includes(k))));
  if(!hit.length) return sec('调用关系', '<span style="color:var(--muted)">本层无边命中（可能为跨层，见对应层）</span>');
  return sec('调用关系（本层 '+hit.length+' 条）', hit.map(e=>`<div class="edge">${esc(e.from)} <span class="ar">→</span> ${esc(e.to)}<br><span style="color:#94a3b8">${esc(e.evidence||'')}</span></div>`).join(''));
}
function showDetail(el, kind){
  const L = findLayerOf(el); if(!L){ return; }
  let html = '';
  if(kind==='mod'){
    const nm = el.querySelector('.nm').textContent, rs = el.querySelector('.rs').textContent;
    const m = L.modules.find(x=>x.name===nm);
    const nf=m.files.length, ns=m.files.reduce((a,f)=>a+f.symbols.length,0);
    html += h3(nm, L.title+' · 模块') + sec('职责', rs||'（未标注）') + sec('规模', nf+' 个文件 · '+ns+' 个符号');
    html += edgeList(L, nm, m.files.map(f=>f.path));
  }else if(kind==='file'){
    const path = el.dataset.path;
    html += h3(shortPath(path), L.title+' · 文件') + sec('路径', '<code>'+esc(path)+'</code>');
    html += edgeList(L, path, [path]);
  }else{
    const name = el.dataset.name, path = el.dataset.path, wired = el.dataset.wired==='true';
    html += h3(name, L.title+' · '+(el.dataset.kind||'函数'));
    html += sec('位置', '<code>'+esc(path)+':'+(el.dataset.line||'?')+'</code>');
    html += sec('职责', el.dataset.resp||'（未标注）');
    html += sec('接线', wired?'<span class="badge b-ok">有生产调用</span>':'<span class="badge b-un">未接线</span>');
    html += edgeList(L, name, [path]);
  }
  detail.innerHTML = html; detail.scrollTop = 0;
}

document.getElementById('search').addEventListener('input', e=>{
  const q = e.target.value.trim().toLowerCase();
  document.querySelectorAll('.hit').forEach(x=>x.classList.remove('hit'));
  if(!q) return;
  let first=null;
  document.querySelectorAll('.mod, .file, .sym').forEach(node=>{
    const txt = (node.dataset.name||node.dataset.path||node.querySelector('.nm')?.textContent||'').toLowerCase();
    if(txt.includes(q)){ node.classList.add('hit'); if(!first) first=node; }
  });
  if(first){ first.scrollIntoView({block:'center',behavior:'smooth'}); const d=first.closest('.mod'); if(d) d.classList.add('open'); }
});

let uwOn=false;
document.getElementById('btnUnwired').addEventListener('click',e=>{
  uwOn=!uwOn; document.body.classList.toggle('uw-only',uwOn); e.target.classList.toggle('on',uwOn);
});
document.getElementById('btnExpand').addEventListener('click',()=>{
  document.querySelectorAll('.mod').forEach(m=>m.classList.add('open'));
  document.querySelectorAll('.file').forEach(f=>f.setAttribute('open',''));
});
document.getElementById('btnCollapse').addEventListener('click',()=>{
  document.querySelectorAll('.mod').forEach(m=>m.classList.remove('open'));
  document.querySelectorAll('.file').forEach(f=>f.removeAttribute('open'));
});
function setScale(s){ scale=Math.min(2.2,Math.max(.5,s)); canvas.style.transform=`scale(${scale})`; document.getElementById('zTxt').textContent=Math.round(scale*100)+'%'; }
document.getElementById('zIn').addEventListener('click',()=>setScale(scale+.1));
document.getElementById('zOut').addEventListener('click',()=>setScale(scale-.1));
</script>
</body>
</html>"""

html = TPL.replace("/*__DATA__*/null", DATA_JSON).replace("/*__DATE__*/", data["generated_at"])
open(OUT, "w", encoding="utf-8").write(html)
print("WROTE:", OUT)
print("SIZE KB:", round(len(html.encode('utf-8'))/1024, 1))
print("layers:", len(data["layers"]))
