#!/usr/bin/env python3
"""add_shader_units.py —— 给离线 shader cache 的 index.json 键层补充 "units" 字段。

背景：
  部分游戏语料里的 `binding = 32 + 稠密序号`，而 guest 真正的 NVN texture unit 是：
      unit = (handle_offset - 0x20) / 8
  该字段位于 `_index[<key>][stageN].tex[].handle_offset`。若运行时直接按稠密序号
  读取纹理槽位，当真实 unit 存在跳号时会错位采样。

产出（只读原语料，写到独立输出路径）：
  <out>  = 原 index.json 每个键层多一个 "units":"1,9,2,..."（按 slot 升序，
           第 i 个元素 = 稠密序号 i 的真实 unit），紧凑 JSON。

用法：
  python3 tools/add_shader_units.py --src <原始 index.json> --out <工作副本 index_m27a.json> [--check <key>]
"""
import argparse
import json
import os
import sys

HANDLE_BASE = 0x20
HANDLE_STRIDE = 8


def units_for(entry: dict):
    """返回 (units 列表, 选用的 stage 名)。优先读 entry['stage'] 指向的 stageN.tex[]。"""
    st = entry.get("stage")
    order = ["stage0", "stage1"] if st == 0 else ["stage1", "stage0"]
    for name in order:
        sub = entry.get(name)
        if not isinstance(sub, dict):
            continue
        tex = sub.get("tex")
        if not isinstance(tex, list):
            continue
        pairs = []
        for t in tex:
            ho = t.get("handle_offset")
            sl = t.get("slot")
            if ho is None or sl is None:
                continue
            pairs.append((int(sl), (int(ho) - HANDLE_BASE) // HANDLE_STRIDE))
        pairs.sort()
        return [u for _, u in pairs], name
    return [], None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", required=True, help="原始 shader index.json 路径（只读）")
    ap.add_argument("--out", required=True, help="输出工作副本路径（如 index_m27a.json）")
    ap.add_argument("--check", default=None, help="可选：打印指定 key 的 units 映射供人工核对")
    args = ap.parse_args()

    with open(args.src, "r", encoding="utf-8") as f:
        doc = json.load(f)
    idx = doc["_index"]

    n_keys = n_units = 0
    n_pairs = n_same = 0
    n_empty_ctx = n_empty_slots = 0
    umax = -1
    slot_gap = []
    stage_pick = {"stage1": 0, "stage0": 0, None: 0}

    for k, e in idx.items():
        n_keys += 1
        us, which = units_for(e)
        stage_pick[which] = stage_pick.get(which, 0) + 1
        if not us:
            e["units"] = ""
            n_units += 1
            if int(e.get("ntex") or 0) > 0:
                n_empty_ctx += 1
                n_empty_slots += int(e.get("ntex") or 0)
            continue
        e["units"] = ",".join(str(u) for u in us)
        n_units += 1
        for i, u in enumerate(us):
            n_pairs += 1
            if u == i:
                n_same += 1
            if u > umax:
                umax = u
        if len(us) != int(e.get("ntex") or 0):
            slot_gap.append((k, len(us), e.get("ntex")))

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"))

    print("[shader-units] keys=%d with_units_field=%d" % (n_keys, n_units))
    print(
        "[shader-units] pairs=%d dense_eq_unit=%d (%.1f%%) mismatched=%d"
        % (n_pairs, n_same, (100.0 * n_same / n_pairs) if n_pairs else 0.0, n_pairs - n_same)
    )
    print("[shader-units] unit_max=%d stage_pick=%s" % (umax, stage_pick))
    print("[shader-units] len(units)!=ntex keys=%d" % len(slot_gap))
    for k, a1, b1 in slot_gap[:8]:
        print("               %s units=%d ntex=%s" % (k, a1, b1))
    print(
        "[shader-units] keys_with_ntex_but_no_units=%d of %d (%.1f%%); uncovered (key,slot)=%d (%.1f%% of %d)"
        % (
            n_empty_ctx,
            n_keys,
            100.0 * n_empty_ctx / max(1, n_keys),
            n_empty_slots,
            100.0 * n_empty_slots / max(1, n_pairs + n_empty_slots),
            n_pairs + n_empty_slots,
        )
    )
    print(
        "[shader-units] src=%s (%d B) -> out=%s (%d B)"
        % (args.src, os.path.getsize(args.src), args.out, os.path.getsize(args.out))
    )

    if args.check:
        e = idx.get(args.check)
        print(
            "[shader-units] check %s stage=%s ntex=%s units=%r"
            % (args.check, e and e.get("stage"), e and e.get("ntex"), e and e.get("units"))
        )
        if e:
            for name in ("stage1", "stage0"):
                sub = e.get(name) or {}
                for t in sub.get("tex", []) or []:
                    print(
                        "               %s slot=%s handle_offset=%s -> unit=%s type=%s"
                        % (
                            name,
                            t.get("slot"),
                            t.get("handle_offset"),
                            (t.get("handle_offset") - HANDLE_BASE) // HANDLE_STRIDE,
                            t.get("type"),
                        )
                    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
