"""架构清单归一化：把 7 个子代理产出的不同结构 JSON 统一为 _render.json。

用法（在任意目录）：
    python docs/架构清单/normalize.py

读取本目录下 L1/L2a/L2b/L3/L4/L5L6/app-api.json，输出 _render.json（按六层+app-api 重组）。
本脚本只读代码清单、只写 _render.json，不改任何生产代码。
"""
import json, os, re
from datetime import date

BASE = os.path.dirname(os.path.abspath(__file__))
D = BASE
FILES = ["L1.json", "L2a.json", "L2b.json", "L3.json", "L4.json", "L5L6.json", "app-api.json"]


def sym(name, line=None, kind="function", resp="", wired=True):
    return {"name": str(name), "line": line, "kind": kind, "responsibility": resp, "wired": bool(wired)}


def parse_name_line(s):
    m = re.match(r"^(.*?)\((\d+)\)$", s.strip())
    return (m.group(1), int(m.group(2))) if m else (s.strip(), None)


def norm_layer(fname):
    j = json.load(open(os.path.join(D, fname), encoding="utf-8"))
    layer = j.get("layer") or fname.replace(".json", "")
    title = j.get("title") or j.get("layer_name") or layer
    mods_out = []
    for m in j.get("modules") or []:
        # 变体 C：文件级模块（public_functions / file+无files）
        if "public_functions" in m or ("file" in m and "files" not in m):
            files = [{"path": m.get("file", ""), "symbols":
                      [sym(f.get("name"), f.get("line"), "tool" if f.get("is_tool") else "function", f.get("signature", ""), f.get("wired", True)) for f in (m.get("public_functions") or [])]
                      + [sym(c.get("name"), c.get("line"), "class", "", c.get("wired", True)) for c in (m.get("public_classes") or [])]}]
            mods_out.append({"name": m.get("group") or m.get("purpose") or m.get("file", ""), "responsibility": m.get("purpose", ""), "files": files})
            continue
        files = []
        resp = m.get("responsibility", "") or m.get("description", "")
        for f in (m.get("files") or []):
            if "p" in f:  # 变体 B：压缩键 p/s/w/note
                syms = []
                for s in (f.get("s") or []):
                    nm, ln = parse_name_line(s)
                    syms.append(sym(nm, ln, "function", f.get("note", ""), f.get("w", True)))
                files.append({"path": f.get("p", ""), "symbols": syms})
            else:  # 变体 A/D：path + symbols[]
                syms = [sym(s.get("name"), s.get("line"), s.get("kind", "function"), s.get("responsibility", ""), s.get("wired", True)) for s in (f.get("symbols") or [])]
                files.append({"path": f.get("path", ""), "symbols": syms})
        mods_out.append({"name": m.get("name", ""), "responsibility": resp, "files": files})
    edges_out = [{"from": e.get("from") or e.get("consumer") or "", "to": e.get("to") or e.get("target") or "",
                  "kind": e.get("kind", "call"),
                  "evidence": e.get("evidence", "") or (", ".join(e.get("resolves_to", [])) if isinstance(e.get("resolves_to"), list) else "")}
                 for e in (j.get("edges") or [])]
    unw_out = [{"symbol": u.get("symbol") or u.get("item") or "", "location": u.get("location") or u.get("file") or u.get("path") or "",
                "reason": u.get("reason", ""), "flag": u.get("flag") or ""} for u in (j.get("unwired") or [])]
    ver_out = []
    for v in j.get("verified") or []:
        item = v.get("item") or v.get("claim") or ""
        concl = v.get("conclusion") or ""
        if not concl:
            concl = v.get("status", "")
            extras = {k: v[k] for k in v if k not in ("item", "claim", "status", "prev", "verdict")}
            if extras:
                concl = (concl + " " + json.dumps(extras, ensure_ascii=False))[:400]
        ver_out.append({"item": item, "conclusion": concl})
    return {"layer": layer, "title": title, "modules": mods_out, "edges": edges_out, "unwired": unw_out, "verified": ver_out}


def merge_dupe(mods):
    """按 name 合并重复模块（L3 文件级数据会产生同名 group），files 累加。"""
    idx, out = {}, []
    for m in mods:
        n = m["name"] or "未分组"
        if n in idx:
            out[idx[n]]["files"].extend(m["files"])
            if not out[idx[n]]["responsibility"]:
                out[idx[n]]["responsibility"] = m["responsibility"]
        else:
            idx[n] = len(out)
            out.append({"name": n, "responsibility": m["responsibility"], "files": list(m["files"])})
    return out


raw = {norm_layer(f)["layer"]: norm_layer(f) for f in FILES}


def layer_block(lid, title, mods, src_layers):
    edges, unw, ver = [], [], []
    for s in src_layers:
        edges += raw[s]["edges"]; unw += raw[s]["unwired"]; ver += raw[s]["verified"]
    return {"id": lid, "title": title, "modules": merge_dupe(mods),
            "edges": edges, "unwired": unw, "verified": ver}


l5l6 = raw["L5+L6"]["modules"]
l5 = [m for m in l5l6 if m["name"].startswith("L5")]
l6 = [m for m in l5l6 if not m["name"].startswith("L5")]

render = [
    layer_block("L1", "L1 交互与运行时", raw["L1"]["modules"], ["L1"]),
    layer_block("L2", "L2 编排", raw["L2a"]["modules"] + raw["L2b"]["modules"], ["L2a", "L2b"]),
    layer_block("L3", "L3 工具与集成", raw["L3"]["modules"], ["L3"]),
    layer_block("L4", "L4 记忆与知识", raw["L4"]["modules"], ["L4"]),
    layer_block("L5", "L5 模型", l5, ["L5+L6"]),
    layer_block("L6", "L6 离线调优", l6, ["L5+L6"]),
    layer_block("app-api", "app-api 跨仓（Node/TS）", raw["app-api"]["modules"], ["app-api"]),
]

out = {"generated_at": date.today().isoformat(), "layers": render}
open(os.path.join(D, "_render.json"), "w", encoding="utf-8").write(json.dumps(out, ensure_ascii=False, indent=1))

tot = {"m": 0, "f": 0, "s": 0, "e": 0, "u": 0, "v": 0}
for L in render:
    m = len(L["modules"]); f = sum(len(x["files"]) for x in L["modules"])
    s = sum(len(fl["symbols"]) for x in L["modules"] for fl in x["files"])
    print(f'{L["id"]:8s} {L["title"]:22s} modules={m:3d} files={f:4d} symbols={s:5d} edges={len(L["edges"]):3d} unwired={len(L["unwired"]):3d} verified={len(L["verified"]):2d}')
    for k, val in (("m", m), ("f", f), ("s", s), ("e", len(L["edges"])), ("u", len(L["unwired"])), ("v", len(L["verified"]))):
        tot[k] += val
print("-" * 80)
print("TOTAL modules=%d files=%d symbols=%d edges=%d unwired=%d verified=%d" % (tot["m"], tot["f"], tot["s"], tot["e"], tot["u"], tot["v"]))
