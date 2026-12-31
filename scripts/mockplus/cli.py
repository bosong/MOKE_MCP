"""cli.py - 各子命令的 action 实现。

调用约定:每个 action_<name>(args) 返回退出码 int。
- args 是 argparse.Namespace
- 标准输出走 stdout(用户/下游消费)
- 进度 / 错误走 stderr
"""
import argparse as _argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import List

import client
import transform as _transform


# ============================================================
# cookie
# ============================================================

def action_cookie(args) -> int:
    sub = args.cookie_cmd

    if sub == "set":
        if getattr(args, "from_file", None):
            p = Path(args.from_file)
            if not p.exists():
                print(f"ERR: 文件不存在: {p}", file=sys.stderr)
                return 11
            content = p.read_text(encoding="utf-8-sig")
        elif sys.stdin.isatty():
            print("粘贴 cookie(单行),回车结束:", file=sys.stderr)
            content = sys.stdin.readline()
        else:
            content = sys.stdin.read()
        if not content.strip():
            print("ERR: cookie 为空", file=sys.stderr)
            return 12
        client.write_cookie(content)
        print(f"OK: cookie 已写入 {client.cookie_file_path()}", file=sys.stderr)
        return 0

    if sub == "test":
        return client.test_cookie_api(args.app_id)

    if sub == "status":
        s = client.cookie_status()
        if getattr(args, "json", False):
            print(json.dumps(s, ensure_ascii=False))
            return 0
        if not s["exists"]:
            print(f"Status:  未配置(运行 `mockplus cookie set`)")
            print(f"Path:    {s['path']}")
            return 0
        print(f"Path:    {s['path']}")
        print(f"Mode:    {s['mode']}")
        if "set_at" in s:
            print(f"SetAt:   {time.ctime(s['set_at'])}")
        if "expires_at" in s:
            print(f"Expires: {time.ctime(s['expires_at'])} ({s['days_left']} 天后)")
        return 0

    if sub == "clear":
        fp = client.cookie_file_path()
        if fp.exists():
            fp.unlink()
            print(f"OK: 已删除 {fp}", file=sys.stderr)
        return 0

    if sub == "path":
        print(client.cookie_file_path())
        return 0

    return 2


# ============================================================
# tree
# ============================================================

def _node_summary_json(node: dict) -> dict:
    is_group = node.get("isGroup", False)
    out = {
        "id": node.get("_id"),
        "name": node.get("name", ""),
        "kind": "group" if is_group else "page",
    }
    if not is_group:
        size = node.get("size") or {}
        if size:
            out["size"] = {"width": size.get("width"), "height": size.get("height")}
        if node.get("device"):
            out["device"] = node["device"]
    children = node.get("children") or []
    if children:
        out["children"] = [_node_summary_json(c) for c in children]
    return out


def action_tree(args) -> int:
    idx = client.fetch_index(args.app_id, refresh=args.refresh)

    if getattr(args, "flat", False):
        pages, groups = client.flatten_pages(idx)
        print(json.dumps({"pages": pages, "groups": groups}, ensure_ascii=False, indent=2))
        return 0

    if args.format == "json":
        out = [_node_summary_json(root) for root in idx["payload"]["pages"]]
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    # text 格式
    def walk(node, depth):
        indent = "  " * depth
        if node.get("isGroup", False):
            print(f"{indent}📁 {node.get('name','?')}  [{node['_id']}]")
        else:
            size = node.get("size") or {}
            sz = f"({size.get('width','?')}x{size.get('height','?')})" if size else ""
            print(f"{indent}📄 {node.get('name','?')}  [{node['_id']}]  {sz}")
        for c in node.get("children", []):
            walk(c, depth + 1)

    for root in idx["payload"]["pages"]:
        walk(root, 0)

    # 孤儿 page 警告
    pages, groups = client.flatten_pages(idx)
    group_ids = {g["id"] for g in groups}
    for p in pages:
        parent = p.get("parentID", "")
        if parent and parent not in group_ids:
            print(f"⚠️  孤儿 page {p['id']} (parentID={parent} 不在树里): {p['name']}",
                  file=sys.stderr)
    return 0


# ============================================================
# data
# ============================================================


def _load_page(app_id, target_id, refresh, *, suggest_tree=False):
    kind = "app"
    if target_id:
        index = client.fetch_index(app_id, refresh=refresh)
        pages, groups = client.flatten_pages(index)
        page_meta = next((page for page in pages if page["id"] == target_id), None)
        if page_meta is not None:
            data = client.get_page_data_cached(app_id, page_meta, refresh=refresh)
            return page_meta, data
        kind = "group" if any(group["id"] == target_id for group in groups) else "notfound"

    if kind == "group" and suggest_tree:
        print(f"ERR: URL 指向 group,先用 `mockplus tree {app_id}` 浏览找到具体 page id",
              file=sys.stderr)
    else:
        print(f"ERR: TARGET_ID={target_id} 不是 page(kind={kind})", file=sys.stderr)
    return None


def action_data(args) -> int:
    app_id, target_id = client.parse_url_or_short(args.url)
    page = _load_page(app_id, target_id, args.refresh, suggest_tree=True)
    if page is None:
        return 22
    return _write_data(args, app_id, *page)


def _write_data(args, app_id, page_meta, data) -> int:
    result = _transform.transform(data, page_meta, app_id,
                                  coords=getattr(args, "coords", "relative"))

    # 单位缩放(可选):在序列化/蒸馏前作用于 dict,json/yaml/raw 一致
    scale = getattr(args, "scale", 1.0)
    if scale and scale != 1.0:
        import scale as _scale
        _scale.apply_scale(result, scale)

    # 校验:断言关键字段(替代砍掉的 _schema.py)
    try:
        assert "metadata" in result and result["metadata"].get("pageId"), "metadata.pageId 缺失"
        assert isinstance(result["nodes"], list), "nodes 不是 list"
        assert isinstance(result["globalVars"]["styles"], dict), "globalVars.styles 不是 dict"
    except AssertionError as e:
        print(f"ERR: transform 输出校验失败: {e}", file=sys.stderr)
        return 2

    # 输出(v0.7:YAML 默认经 distill 蒸馏;--raw 或蒸馏失败回退原文,绝不出半成品)
    out_text = _transform.serialize(result, fmt=args.format)
    if args.format == "yaml" and not getattr(args, "raw", False):
        try:
            import distill
            out_text, dstats = distill.apply_text(out_text)
            print(f"OK: distilled -{dstats['saved_pct']}% "
                  f"(layouts {dstats['layouts_inlined']} inlined, uuid {dstats['uuids']})",
                  file=sys.stderr)
            if dstats.get("legacy_coordinate_space"):
                print("WARN: 输入坐标空间非 parent-relative——pos 为原语义(勿当相对父坐标),"
                      "已写 _meta.distillWarnings", file=sys.stderr)
        except Exception as e:
            print(f"WARN: distill 失败,已回退未蒸馏原文: {e}", file=sys.stderr)
    if args.out and args.out != "-":
        Path(args.out).write_bytes(out_text.encode("utf-8"))
        print(f"OK: 写入 {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(out_text)
        if not out_text.endswith("\n"):
            sys.stdout.write("\n")

    # --stats:额外输出统计到 stderr
    if args.stats:
        stats = _transform.compute_stats(result)
        print("---- stats ----", file=sys.stderr)
        print(json.dumps(stats, ensure_ascii=False, indent=2), file=sys.stderr)
    return 0


# ============================================================
# download
# ============================================================

def action_download(args) -> int:
    app_id, target_id = client.parse_url_or_short(args.url)
    page = _load_page(app_id, target_id, args.refresh)
    if page is None:
        return 22
    return _download_assets(args, *page)


def _download_assets(args, page_meta, data) -> int:
    # 解析 --nodes
    wanted = None
    if args.nodes and args.nodes != "all":
        wanted = set(args.nodes.split(","))

    slices = client.extract_slices(data, wanted=wanted)
    out_dir = Path(args.out) if args.out else Path("./mockplus-assets") / page_meta["id"]
    out_dir.mkdir(parents=True, exist_ok=True)

    # 写 manifest
    manifest_fp = out_dir / "assets-manifest.json"
    manifest_fp.write_bytes(json.dumps({"slices": slices},
                                       ensure_ascii=False, indent=2).encode("utf-8"))
    print(f"目标切图: {len(slices)} 个 → {out_dir}", file=sys.stderr)

    stats = client.download_slices(slices, out_dir, refresh=args.refresh)
    # 逐个 ref 判定是否命中(避免按 hash 去重后误报)
    unmatched = sorted(w for w in wanted if not client.extract_slices(data, wanted={w})) \
        if wanted is not None else []
    if unmatched:
        print(f"WARN: 未匹配的 ref: {', '.join(unmatched)}", file=sys.stderr)
    stats["unmatched"] = unmatched
    if getattr(args, "json", False):
        print(json.dumps(stats, ensure_ascii=False))
        return 0
    print(f"OK: 下载 {stats['ok']} (cached={stats['cached']}, "
          f"fail={stats['fail']}, total_files={stats['total']})",
          file=sys.stderr)

    if args.include_design:
        design_fp = out_dir / "design.png"
        if client.download_page_image(page_meta, design_fp, refresh=args.refresh):
            print(f"OK: design.png → {design_fp}", file=sys.stderr)
        else:
            print(f"WARN: 无 page imageURL,跳过 design.png", file=sys.stderr)

    return 0


# ============================================================
# all
# ============================================================


def action_all(args) -> int:
    app_id, target_id = client.parse_url_or_short(args.url)
    out_root = Path(args.out_dir) if args.out_dir else \
        Path(f"./mockplus-cache/{app_id}/{target_id}")
    out_root.mkdir(parents=True, exist_ok=True)

    print(f"[mockplus all] APP_ID={app_id}  PAGE_ID={target_id}  out={out_root}",
          file=sys.stderr)

    page = _load_page(app_id, target_id, args.refresh, suggest_tree=True)
    if page is None:
        return 22
    page_meta, data = page

    # 1) data → data.yaml
    data_ns = _argparse.Namespace(
        out=str(out_root / "data.yaml"),
        format="yaml", coords=getattr(args, "coords", "relative"),
        stats=False,
    )
    rc = _write_data(data_ns, app_id, page_meta, data)
    if rc != 0:
        return rc

    # 2) download → assets/
    assets_dir = out_root / "assets"
    download_ns = _argparse.Namespace(
        out=str(assets_dir), nodes="all", include_design=False, refresh=args.refresh,
    )
    rc = _download_assets(download_ns, page_meta, data)
    if rc != 0:
        return rc

    # 3) design.png 单独放外层(spec §5.3)
    design_fp = out_root / "design.png"
    if client.download_page_image(page_meta, design_fp, refresh=args.refresh):
        print(f"OK: design.png → {design_fp}", file=sys.stderr)

    print(f"\n==== 完成 ====", file=sys.stderr)
    print(f"页目录:     {out_root}", file=sys.stderr)
    print(f"data.yaml:  {out_root}/data.yaml", file=sys.stderr)
    print(f"design.png: {out_root}/design.png", file=sys.stderr)
    print(f"assets:     {assets_dir}/  ({len(list(assets_dir.glob('*.png')) + list(assets_dir.glob('*.svg')))} 个文件)",
          file=sys.stderr)
    return 0
