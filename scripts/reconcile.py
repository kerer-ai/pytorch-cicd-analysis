# -*- coding: utf-8 -*-
"""对账引擎（纯分析 + 补丁产出）：不落黑名单副本，变更以补丁形式交人工应用。

数据流：
  1. 运行时读取上游 conf（fetch_upstream.py --fetch-conf 拉取到 --upstream-conf-dir），
     构建 U / 索引 / 日志精确匹配库；本仓库不保存黑名单副本。
  2. 读 parsed_cases.json：加入线含全量 nightly 最近 RECENT_RUNS 次 run 的观测，
     删减线只含本次触发的 blacklist-test run（均带 run_id/ts），不依赖本地历史。
  3. judge_add / judge_remove 判定（judge.py）：加入阈值 ADD_THRESHOLD=2，
     删减以本次 run 为准（REMOVE_THRESHOLD=1）。加入线以 conf/error_routing.json
     为主判定（按目标文件分组）：先 nodeid 路径规则（仅标注），再按 hardware /
     dtype 的日志规则、temporary 的 api-ATen 规则决定 category 与落盘文件；
     上游已有分组仅用于同文件去重与异文件冲突校验，路由未命中交人工。
  4. 输出 out/candidates.json + out/audit_preview.json + out/summary.md（制品，人工消费）。
  5. 把 add/remove 应用到 conf 内存副本，生成 out/blacklist_update.patch
     （针对上游 ci-test 分支路径的 unified diff，空变更时为空文件）。

补丁由人工在上游仓库根目录 `git apply -p1 <patch>` 应用；本仓库不写黑名单本身。
类型 A/B/C 文件经 serialize/roundtrip 保证最小 diff；running_skiped 是
nodeid -> reason 字典，不自动改写，其 remove 候选记入 skipped_removes 交人工。
"""
from __future__ import annotations

import argparse
import datetime
import difflib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import blacklist_common as bc
import judge

# 补丁内使用的上游相对路径（在上游仓库根目录 git apply -p1 可直接应用）
CONF_REL_PREFIX = ".github/config/blacklist_testccases/conf"


def _serialize_conf(filename: str, data) -> str:
    if filename in bc.TYPE_A_FILES:
        return bc.serialize_type_a(data)
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _apply_adds(data, filename: str, adds: list):
    """把 add 候选并入 conf 数据；返回 (已应用数, 无法定位 log 分组的 nodeid 列表, 新建分组数)。

    conf 的 log 是数组，按其中每个元素建立「元素 -> 分组」映射；
    候选自带 group_log（判定阶段命中的那个元素），据此定位插入分组。
    ops 命中的候选带 new_group=True，找不到分组时在文件末尾新建一条。
    temporary 是 _meta + groups[] 结构，按候选的 target_group.issue 追加节点。
    """
    if filename == bc.FILE_TEMP:
        return _apply_temp_adds(data, adds)
    if filename not in bc.TYPE_A_FILES:
        # 非类型 A 无 log 分组，无法自动定位插入点，交人工
        return 0, [a["nodeid"] for a in adds], 0
    by_log = {}
    for ent in data:
        for item in bc.normalize_logs(ent.get("log")):
            by_log.setdefault(item.strip(), ent)
    applied, skipped, created = 0, [], 0
    for a in adds:
        glog = (a.get("group_log") or "").strip()
        ent = by_log.get(glog)
        if ent is None:
            if not (a.get("new_group") and glog):
                skipped.append(a["nodeid"])
                continue
            ent = {"log": [glog], "category": a.get("category", ""), "nodeids": {}}
            data.append(ent)
            by_log[glog] = ent
            created += 1
        nodeids = ent.setdefault("nodeids", {})
        if a["nodeid"] in nodeids:
            continue
        nodeids[a["nodeid"]] = {"cann": a.get("cann", ""), "issue": a.get("issue", "")}
        applied += 1
    return applied, skipped, created


def _apply_temp_adds(data, adds):
    """把候选追加到 temporary 分组：按 target_group.issue 定位，缺失则新建该分组。"""
    groups = data.setdefault("groups", [])
    applied, skipped, created = 0, [], 0
    for a in adds:
        spec = a.get("target_group") or {}
        issue = (spec.get("issue") or "").strip()
        group = None
        if issue:
            for g in groups:
                if (g.get("issue") or "").strip() == issue:
                    group = g
                    break
        if group is None:
            if not issue:
                skipped.append(a["nodeid"])
                continue
            group = {
                "category": spec.get("category") or a.get("category", ""),
                "reason": spec.get("reason", ""),
                "issue": issue,
                "nodes": [],
            }
            groups.append(group)
            created += 1
        nodes = group.setdefault("nodes", [])
        if a["nodeid"] in nodes:
            continue
        nodes.append(a["nodeid"])
        applied += 1
    if applied or created:
        meta = data.setdefault("_meta", {})
        meta["group_count"] = len(groups)
        meta["total_nodes"] = sum(len(g.get("nodes", [])) for g in groups)
    return applied, skipped, created


def _apply_removes(data, filename: str, removes: list) -> int:
    """从 conf 数据删除 remove 候选；分组删空则一并移除。返回删除数。"""
    nids = {r["nodeid"] for r in removes}
    applied = 0
    if filename in bc.TYPE_A_FILES:
        kept = []
        for ent in data:
            nodeids = ent.get("nodeids", {})
            for nid in list(nodeids):
                if nid in nids:
                    del nodeids[nid]
                    applied += 1
            if nodeids:
                kept.append(ent)
        data[:] = kept
    elif filename == bc.FILE_TEMP:
        groups = []
        for g in data.get("groups", []):
            nodes = g.get("nodes", [])
            remain = [n for n in nodes if n not in nids]
            applied += len(nodes) - len(remain)
            g["nodes"] = remain
            if remain:
                groups.append(g)
        data["groups"] = groups
        if applied:
            meta = data.get("_meta")
            if meta is not None:
                meta["group_count"] = len(groups)
                meta["total_nodes"] = sum(len(g.get("nodes", [])) for g in groups)
    elif filename == bc.FILE_PLATFORM:
        # 双平台无需看护：从两侧平台通过清单中移除
        for key in ("passed_a3", "passed_a5"):
            lst = data.get(key) or []
            remain = [n for n in lst if n not in nids]
            applied += len(lst) - len(remain)
            data[key] = remain
    return applied


def build_blacklist_patch(add, remove, conf_dir, patch_out, moved=None) -> dict:
    """应用候选到 conf 副本并输出 unified diff（空变更 -> 空文件）。

    platform_passed_diff 的维护口径：
      - remove（双平台无需看护）-> 从 passed_a3/passed_a5 一并清除；
      - moved（单平台 passed）-> 只确保在 passed_<platform>，失败条目保留。
    """
    moved = moved or []
    adds_by, removes_by = {}, {}
    for a in add:
        adds_by.setdefault(a["target_file"], []).append(a)
    for r in remove:
        removes_by.setdefault(r["source_file"], []).append(r)

    files = set(adds_by) | set(removes_by)
    if moved or removes_by:
        platform_path = os.path.join(conf_dir, bc.FILE_PLATFORM)
        if os.path.exists(platform_path):
            files.add(bc.FILE_PLATFORM)

    diffs, applied_adds, applied_removes, applied_moves = [], 0, 0, 0
    skipped = []
    new_groups = 0
    skipped_removes = []
    # 双平台无需看护的节点：离开 U，需同步清掉平台标注
    purged = {r["nodeid"] for r in remove}
    for filename in sorted(files):
        if filename == bc.FILE_RUNNING_SKIPED:
            # running_skiped 是 nodeid -> reason 字典，补丁改写易改错结构，交人工
            skipped_removes.extend(r["nodeid"] for r in removes_by.get(filename, []))
            continue
        path = os.path.join(conf_dir, filename)
        with open(path, encoding="utf-8", newline="") as f:
            raw = f.read()
        data = json.loads(raw)
        if filename == bc.FILE_PLATFORM:
            if filename in removes_by:
                applied_removes += _apply_removes(data, filename, removes_by[filename])
            if purged:
                for key in ("passed_a3", "passed_a5"):
                    data[key] = [n for n in data.get(key, []) if n not in purged]
            if moved:
                applied_moves += _apply_moves(data, moved)
        else:
            if filename in adds_by:
                n, sk, created = _apply_adds(data, filename, adds_by[filename])
                applied_adds += n
                new_groups += created
                skipped.extend(sk)
            if filename in removes_by:
                applied_removes += _apply_removes(data, filename,
                                                  removes_by[filename])
        new = _serialize_conf(filename, data)
        if new == raw:
            continue
        diffs.extend(difflib.unified_diff(
            raw.splitlines(keepends=True), new.splitlines(keepends=True),
            fromfile=f"a/{CONF_REL_PREFIX}/{filename}",
            tofile=f"b/{CONF_REL_PREFIX}/{filename}", n=3))

    text = "".join(diffs)
    if text and not text.endswith("\n"):
        text += "\n"
    parent = os.path.dirname(patch_out)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(patch_out, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return {"patch": patch_out, "applied_adds": applied_adds,
            "applied_removes": applied_removes, "applied_moves": applied_moves,
            "new_groups": new_groups, "skipped_adds": skipped,
            "skipped_removes": skipped_removes, "patch_bytes": len(text)}


def _apply_moves(data, moved: list) -> int:
    """维护平台通过标注：确保 nodeid 在 passed_<platform>，并清掉另一侧。

    失败条目（dtype/hardware/temporary）不动：另一平台仍失败时它必须保留。
    """
    applied = 0
    for m in moved:
        nid, platform = m["nodeid"], m["platform"]
        key = "passed_" + platform
        other = "passed_a5" if platform == "a3" else "passed_a3"
        own = data.setdefault(key, [])
        if nid not in own:
            own.append(nid)
            applied += 1
        others = data.get(other) or []
        if nid in others:
            others.remove(nid)
            data[other] = others
            applied += 1
    return applied


def _window_text(windows) -> str:
    if not windows or not sum(windows.values()):
        return "无可用 run（跳过加入线）"
    return " / ".join(f"{p}:{windows[p]}" for p in sorted(windows))


def _write_summary_md(add, remove, moved, pending, annotated, u_size, out_dir,
                      patch_info=None, join_windows=None, patrol_runs=0,
                      log_changes=None):
    lines = [
        "## 黑名单自动对账候选", "",
        f"- 黑名单全集 U（上游 conf 运行时构建）: {u_size}",
        f"- 加入线窗口（{bc.RUN_LOOKBACK_DAYS} 天内最多 {bc.RECENT_RUNS} 次全量 run）: "
        f"{_window_text(join_windows)}，"
        f"阈值连续 failed≥{bc.ADD_THRESHOLD}（不足时按实际轮次）",
        f"- 删减线（本次触发的 blacklist-test）: {patrol_runs} 轮，"
        f"阈值本次通过（REMOVE_THRESHOLD={bc.REMOVE_THRESHOLD}）",
        f"- add: {len(add)}", f"- remove: {len(remove)}",
        f"- move_passed（仅补平台通过标注，失败条目保留）: {len(moved)}", f"- new_class_pending: {len(pending)}",
        f"- 日志与分组不一致（需复核）: {len(log_changes or [])}",
        f"- 仅标注不加入（CUDA专属 / 滞后解耦文件）: {len(annotated)}", "",
    ]
    if patch_info is not None:
        lines += [
            f"- 补丁: `{patch_info['patch']}` ({patch_info['patch_bytes']} bytes, "
            f"已应用 add={patch_info['applied_adds']}, remove={patch_info['applied_removes']}, "
            f"新建分组={patch_info.get('new_groups', 0)})",
        ]
        if patch_info["skipped_adds"]:
            lines.append(f"- 未能定位 log 分组、需人工处理: {len(patch_info['skipped_adds'])}")
        if patch_info.get("skipped_removes"):
            lines.append(f"- 位于 running_skiped、补丁未自动改写、需人工处理: "
                         f"{len(patch_info['skipped_removes'])}")
        lines += ["", "本仓库不落盘黑名单；补丁请在上游仓库根目录 `git apply -p1 <patch>` 应用。", ""]
    else:
        lines += ["", "本仓库不落盘黑名单；候选请人工应用回上游 `Ascend/pytorch` ci-test 分支 conf。", ""]
    if add:
        lines.append("### 建议加入")
        for i in add:
            if i.get("target_group"):
                how = "指定分组"
            else:
                how = "新建分组" if i.get("new_group") else "已有分组"
            conflict = ""
            if i.get("routing_conflict"):
                conflict = f"，上游原归入 `{i.get('upstream_file')}`（冲突待确认）"
            lines.append(f"- `{i['nodeid']}` -> {i['category']} "
                         f"(`{i['target_file']}`, {how}, "
                         f"匹配={i.get('matched_by', 'log')}{conflict})")
        lines.append("")
    if annotated:
        lines.append("### 仅标注不加入")
        for i in annotated:
            lines.append(f"- `{i['nodeid']}` -> {i['category']}")
        lines.append("")
    if remove:
        lines.append("### 建议删减")
        for i in remove:
            lines.append(f"- `{i['nodeid']}` ({i['source_file']}) {i['reason']}")
        lines.append("")
    if moved:
        lines.append("### 平台通过迁移")
        for i in moved:
            lines.append(f"- `{i['nodeid']}` -> {i['platform']}")
        lines.append("")
    if log_changes:
        lines.append("### 日志与分组不一致（需人工复核）")
        for i in log_changes:
            lines.append(f"- `{i['nodeid']}` ({i['platform']}, "
                         f"{i['source_file']}/{i['category']}) 本次失败日志不再命中"
                         f"原分组，原问题可能已消失，确认后重新归类")
        lines.append("")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def main() -> None:
    p = argparse.ArgumentParser(description="黑名单对账引擎（纯分析）")
    p.add_argument("--parsed", required=True)
    p.add_argument("--upstream-conf-dir", required=True,
                   help="运行时拉取的上游 conf 目录（fetch_upstream.py --fetch-conf）")
    p.add_argument("--out", default="out")
    p.add_argument("--patch-out", default="out/blacklist_update.patch",
                   help="黑名单更新补丁输出路径（空变更时为空文件）")
    p.add_argument("--run-id", type=int, required=True)
    a = p.parse_args()

    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    os.makedirs(a.out, exist_ok=True)

    # 1. 运行时构建 U / 索引 / 精确匹配库（来自上游 conf，非本仓库副本）
    type_a_entries = bc.load_type_a(a.upstream_conf_dir)
    index = bc.build_index(a.upstream_conf_dir)
    u_size = len(bc.collect_nodeids(a.upstream_conf_dir))

    # 2. 判定记录：加入线=最近 N 次全量 run；删减线=本次触发的巡检 run
    payload = json.load(open(a.parsed, encoding="utf-8"))
    parsed = payload["cases"]
    join_runs = len({c.get("run_id", 0) for c in parsed
                     if c.get("source", "full") == "full"})
    join_windows: dict = {}
    for c in parsed:
        if c.get("source", "full") == "full":
            join_windows.setdefault(c.get("platform", ""), set()).add(
                c.get("run_id", 0))
    join_windows = {p: len(v) for p, v in join_windows.items()}
    patrol_runs = len({c.get("run_id", 0) for c in parsed
                       if c.get("source") == "patrol"})
    records = (judge.build_join_records(parsed, index)
               + judge.build_patrol_records(parsed, index))

    # 3. 判定
    add, pending, annotated = judge.judge_add(parsed, index, type_a_entries, records)
    log_changes: list = []
    remove, moved = judge.judge_remove(index, records,
                                       type_a_entries=type_a_entries,
                                       log_changes=log_changes)

    # 4. 候选制品（人工消费；本仓库不落盘黑名单）
    candidates = {"add": add, "annotated": annotated, "remove": remove,
                  "move_passed": moved, "new_class_pending": pending,
                  "log_changed": log_changes}
    with open(os.path.join(a.out, "candidates.json"), "w", encoding="utf-8") as f:
        json.dump(candidates, f, ensure_ascii=False, indent=2)

    # 4b. 把候选应用到 conf 内存副本 -> 上游格式补丁（不写本仓库黑名单）
    patch_info = build_blacklist_patch(add, remove, a.upstream_conf_dir,
                                       a.patch_out, moved=moved)

    audit_preview = {"run_id": a.run_id, "ts": ts, "u_size": u_size,
                     "join_runs": join_runs, "patrol_runs": patrol_runs,
                     "threshold": bc.ADD_THRESHOLD,
                     "remove_threshold": bc.REMOVE_THRESHOLD,
                     "added": len(add), "removed": len(remove),
                     "moved_passed": len(moved), "new_class_pending": len(pending),
                     "log_changed": len(log_changes),
                     "annotated": len(annotated),
                     "window_records": len(records),
                     "patch": patch_info}
    with open(os.path.join(a.out, "audit_preview.json"), "w", encoding="utf-8") as f:
        json.dump(audit_preview, f, ensure_ascii=False, indent=2)
    _write_summary_md(add, remove, moved, pending, annotated, u_size, a.out, patch_info,
                      join_windows, patrol_runs, log_changes)

    print(f"[ANALYZE] U={u_size} join_runs={join_runs} patrol_runs={patrol_runs} "
          f"add={len(add)} "
          f"remove={len(remove)} move_passed={len(moved)} pending={len(pending)} "
          f"log_changed={len(log_changes)} "
          f"annotated={len(annotated)} "
          f"records={len(records)} patch={patch_info['patch_bytes']}B "
          f"(applied add={patch_info['applied_adds']}, "
          f"new_groups={patch_info.get('new_groups', 0)}, "
          f"remove={patch_info['applied_removes']})")


if __name__ == "__main__":
    main()
