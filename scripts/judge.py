# -*- coding: utf-8 -*-
"""判定器（方案 §6）：加入准入 / 删减准出判定。

- judge_add(parsed, index, type_a_entries, records) -> (add, pending, annotated)
  加入准入（§6.1）：failed 且 ∉U 且有 log，且在「上游最近 RECENT_RUNS 次全量 run」
  中连续 failed ≥ ADD_THRESHOLD；可用轮次不足 2 时按实际轮次降级（至少 1 次）。分类以 conf/error_routing.json 为主判定：
  按目标文件分组的报错路由（hardware：double/complex、contiguous、8 维；dtype：ops、
  dtype 缺失、CANN 约束；temporary：disabled_api_aten.json 命中的未支持 API/ATen，
  追加到指定 issue 分组）。上游已有分组仅用于同文件去重与异文件冲突校验；
  路由未命中则交人工（pending，并提示上游文件）。
- judge_remove(index, records) -> (remove, moved)
  删减准出（§6.2）：以「本次触发的 blacklist-test run」为准（REMOVE_THRESHOLD=1），
  a3/a5 各自本次 passed 且无 failed 回退；status=error 且 message 含
  "No testcase in XML"（用例被改名/删除）同样视为该平台可删。
  双平台都成立 -> remove；仅单平台 passed -> move_passed。

阈值见 blacklist_common.ADD_THRESHOLD / REMOVE_THRESHOLD。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import blacklist_common as bc

PLATFORMS = ("a3", "a5")


# ---------------------------------------------------------------------------
# 历史记录装配
# ---------------------------------------------------------------------------
def make_record(nodeid, file, category, issue, platform, status, run_id, ts, source=""):
    return {
        "nodeid": nodeid,
        "file": file,
        "category": category,
        "issue": issue,
        "platform": platform,
        "status": status,
        "source": source,  # "full"(加入线) / "patrol"(删减线)，判定时按 source 分组隔离
        "run_id": run_id,
        "ts": ts,
        "consecutive_passed": 0,  # 判定时重算，不信任存量
    }


def build_join_records(parsed_cases, index):
    """加入方向的观测记录（多轮窗口，含「断连」）。

    - source=="full" 且非黑名单的 failed 节点 -> 记 failed。
    - 同一节点在窗口内先 failed 后 passed -> 记 passed 作为「断连哨兵」，
      让 consecutive_failed 在通过后归零（§6.1 连续语义）。
    - 每条记录使用用例自带的 run_id/ts，按时间升序处理。
    """
    cases = [c for c in parsed_cases if c.get("source", "full") == "full"]
    cases.sort(key=lambda c: (c.get("ts", ""), c.get("run_id", 0)))

    prior_failed = set()
    new = []
    seen = set()
    for c in cases:
        nid = c["nodeid"]
        platform = c.get("platform", "")
        run_id = c.get("run_id", 0)
        key = (nid, platform, run_id)
        if key in seen:
            continue
        seen.add(key)
        if nid in index:
            continue  # 已在黑名单，不参与 join
        status = c["status"]
        if bc.is_failed(status):
            new.append(make_record(nid, "", "", "", platform, status, run_id,
                                   c.get("ts", ""), "full"))
            prior_failed.add((nid, platform))
        elif status == "passed" and (nid, platform) in prior_failed:
            new.append(make_record(nid, "", "", "", platform, status, run_id,
                                   c.get("ts", ""), "full"))
    return new


def build_patrol_records(parsed_cases, index):
    """删减方向的观测记录：source=="patrol" 的黑名单节点复测结果。

    blacklist-test 复测的是「已在黑名单」的 nodeid，passed/failed 均入序列，
    供 judge_remove 统计 per-platform 连续 passed；no_testcase 标记「用例已不存在」
    （status=error，message 含 No testcase in XML）。不在黑名单的忽略。
    """
    cases = [c for c in parsed_cases if c.get("source") == "patrol"]
    cases.sort(key=lambda c: (c.get("ts", ""), c.get("run_id", 0)))

    new = []
    seen = set()
    for c in cases:
        nid = c["nodeid"]
        platform = c.get("platform", "")
        run_id = c.get("run_id", 0)
        key = (nid, platform, run_id)
        if key in seen:
            continue
        seen.add(key)
        meta = index.get(nid)
        if meta is None:
            continue  # 不在黑名单，忽略（可能已被删除）
        rec = make_record(nid, "", meta["category"], meta["issue"],
                          platform, c["status"], run_id, c.get("ts", ""),
                          "patrol")
        rec["no_testcase"] = bool(c.get("no_testcase"))
        new.append(rec)
    return new


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def _series_map(records, source):
    """按 (nodeid, platform) 分组并按时间升序，避免逐个 nodeid 全表扫描（O(N²)）。"""
    d = {}
    for r in records:
        if r.get("source") != source:
            continue
        d.setdefault((r["nodeid"], r["platform"]), []).append(r)
    for v in d.values():
        v.sort(key=lambda r: (r.get("ts", ""), r.get("run_id", 0)))
    return d


def _statuses(recs):
    return [r.get("status", "") for r in recs]


def judge_add(parsed_cases, index, type_a_entries, records, thresholds=None,
              ops=None, api_names=None):
    thresholds = thresholds or bc.THRESHOLDS
    series = _series_map(records, "full")

    # 各平台本次实际可用的全量 run 轮次：上游制品最多凑 2 次，不足时按实际
    # 轮次降级（1 轮则连续 failed 1 次即可），但不会低于 1。
    windows: dict = {}
    for c in parsed_cases:
        if c.get("source", "full") == "full":
            windows.setdefault(c.get("platform", ""), set()).add(c.get("run_id", 0))

    # 每个 (nodeid, platform) 只取最近一次 failed 用例的日志做分类
    latest = {}
    for c in parsed_cases:
        if c.get("source", "full") != "full":
            continue
        if not bc.is_failed(c.get("status", "")):
            continue
        nid = c["nodeid"]
        if nid in index:                       # 已在黑名单 U
            continue
        key = (nid, c.get("platform", ""))
        stamp = (c.get("ts", ""), c.get("run_id", 0))
        if key not in latest or stamp >= latest[key][0]:
            latest[key] = (stamp, c)

    add: list = []
    pending: list = []
    annotated: list = []
    added_nids: set = set()
    pending_nids: set = set()
    annotated_nids: set = set()
    for (nid, platform), (_stamp, c) in latest.items():
        log = (c.get("log") or "").strip()
        if not log:                            # 无日志无法匹配
            continue
        # 1. 可选 nodeid 路径规则（skip_rules，当前配置未启用）：命中仅标注、不加入
        path_rule = bc.match_path_rule(nid)
        if path_rule is not None:
            if nid not in annotated_nids:
                annotated_nids.add(nid)
                annotated.append({"nodeid": nid, "category": path_rule.category,
                                  "platform": platform})
            continue
        # 2. 主判定：按 error_routing.json（以目标文件分组）决定 category 与落盘文件
        rule = bc.classify_by_rules(nid, log, ops, api_names)
        if rule is None:
            # 未命中路由规则：上游已有分组仅作提示，不自动加入，交人工确认
            res = bc.classify_log(log, type_a_entries)
            if nid not in pending_nids:
                pending_nids.add(nid)
                item = {"nodeid": nid, "log": log,
                        "candidate_category": res.category}
                if res.hit:
                    item["upstream_file"] = res.source_file
                pending.append(item)
            continue
        cf, _ = bc.consecutive_tail(
            _statuses(series.get((nid, platform), [])), "failed")
        need = min(thresholds.get(rule.category, bc.ADD_THRESHOLD),
                   max(1, len(windows.get(platform, ()))))
        if cf < need:
            continue
        if nid in added_nids:
            continue
        added_nids.add(nid)
        # 上游已有分组仅用于去重/校验：同文件命中则并入既有分组，异文件记为冲突
        res = bc.classify_log(log, type_a_entries)
        new_group = True
        group_log = rule.group_log
        category = rule.category
        matched_by = rule.rule_name or "rule"
        extra = {}
        if res.hit and res.source_file == rule.target_file:
            new_group = False
            group_log = res.group_log
            category = res.category
            matched_by = "log"
        elif res.hit:
            extra["upstream_file"] = res.source_file
            extra["routing_conflict"] = True
        if rule.group:
            extra["target_group"] = rule.group
        add.append({
            "nodeid": nid,
            "target_file": rule.target_file,
            "log": log,
            "group_log": group_log,
            "category": category,
            "cann": "",
            "issue": (rule.group or {}).get("issue")
                     or bc.ISSUE_BY_CATEGORY.get(category, ""),
            "new_group": new_group,
            "matched_by": matched_by,
            **extra,
        })
    return add, pending, annotated


def judge_remove(index, records, thresholds=None,
                 enforce_issue_closed: bool = False) -> Tuple[list, list]:
    thresholds = thresholds or bc.REMOVE_THRESHOLDS
    series = _series_map(records, "patrol")
    by_nid: dict = {}
    for (nid, platform), recs in series.items():
        by_nid.setdefault(nid, {})[platform] = recs

    remove: list = []
    moved: list = []
    for nid, plats in by_nid.items():
        meta = index.get(nid)
        if meta is None:
            continue
        if meta["file"] == bc.FILE_PLATFORM:
            # passed_diff 语义的完整删减线待确认（§9.2 / RFC），暂不处理
            continue
        cat = meta["category"]
        n = thresholds.get(cat, bc.REMOVE_THRESHOLD)
        ok = {}
        missing = {}
        state = {}
        for platform in PLATFORMS:
            recs = plats.get(platform, [])
            cp, saw_failed = bc.consecutive_tail(_statuses(recs), "passed")
            passed_ok = (cp >= n) and (not saw_failed)
            # 最新一次观测是 error + "No testcase in XML"：用例已被上游改名/删除
            missing[platform] = bool(recs) and bool(recs[-1].get("no_testcase"))
            ok[platform] = passed_ok or missing[platform]
            state[platform] = ("missing" if missing[platform]
                               else ("passed" if passed_ok else ""))
        if cat in (bc.CATEGORY_DEVICE, bc.CATEGORY_CANN) and enforce_issue_closed:
            # §6.2：device/cann 类额外校验 issue 已关闭
            # TODO(§9.4)：实现 issue 关闭状态查询（gitcode/gh api），当前 stub 不校验
            pass
        if ok.get("a3") and ok.get("a5"):
            gone = missing.get("a3") or missing.get("a5")
            remove.append({"nodeid": nid, "source_file": meta["file"],
                           "reason": "用例不存在（No testcase in XML）" if gone
                           else "双平台连续通过"})
        elif state.get("a3") == "passed":
            moved.append({"nodeid": nid, "platform": "a3"})
        elif state.get("a5") == "passed":
            moved.append({"nodeid": nid, "platform": "a5"})
    return remove, moved


# ---------------------------------------------------------------------------
# 独立 CLI（便于调试判定逻辑，不写文件，仅打印）
# ---------------------------------------------------------------------------
def main() -> None:
    p = argparse.ArgumentParser(description="判定器：加入/删减候选")
    p.add_argument("--parsed", required=True)
    p.add_argument("--config-dir", default="reports/upstream_conf",
                   help="运行时拉取的上游 conf 目录（fetch_upstream.py --fetch-conf）")
    a = p.parse_args()

    parsed = json.load(open(a.parsed, encoding="utf-8"))["cases"]
    index = bc.build_index(a.config_dir)
    type_a_entries = bc.load_type_a(a.config_dir)
    records = (build_join_records(parsed, index)
               + build_patrol_records(parsed, index))

    add, pending, annotated = judge_add(parsed, index, type_a_entries, records)
    remove, moved = judge_remove(index, records)
    print(json.dumps({"add": add, "annotated": annotated, "remove": remove,
                      "move_passed": moved, "new_class_pending": pending},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()