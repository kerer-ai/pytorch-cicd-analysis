# -*- coding: utf-8 -*-
"""判定器（方案 §6）：加入准入 / 删减准出判定。

- judge_add(parsed, index, type_a_entries, records) -> (add, pending, annotated)
  加入准入（§6.1）：failed 且 ∉U 且有 log，且 7 天内最近一次全量 run 为 failed
  （阈值 ADD_THRESHOLD，按实际可用轮次自适应，至少 1 次）。分类以 conf/error_routing.json 为主判定：
  按目标文件分组的报错路由（hardware：double/complex、contiguous、8 维；dtype：ops、
  dtype 缺失、CANN 约束；temporary：disabled_api_aten.json 命中的未支持 API/ATen，
  追加到指定 issue 分组）。上游已有分组仅用于同文件去重与异文件冲突校验；
  路由未命中则交人工（pending，并提示上游文件）。新增节点的 cann 字段由
  两平台日志中的 aclnn 接口拼成 `A3|A5`（缺失侧留空）。
- judge_remove(index, records) -> (remove, moved)
  删减准出（§6.2）：以「本次触发的 blacklist-test run」为准（REMOVE_THRESHOLD=1），
  a3/a5 各自本次 passed 且无 failed 回退；status=error 且 message 含
  "No testcase in XML"（用例被改名/删除）同样视为该平台可删。
  双平台都成立 -> remove；仅单平台 passed -> move_passed。
  move_passed 只是「平台通过标注」：失败条目保留（另一平台仍失败），
  只在 platform_passed_diff 的 passed_a3/a5 中确保存在并清掉另一侧，
  不把节点从 dtype/hardware/temporary 里迁走。
  status=skipped 视为本次未执行、不需要看护，按「该平台可删」处理
  （不产生 move_passed，避免把 skipped 记成 passed）。
  对 failed 额外做日志校验（同因/异因/未知）：异因说明旧分组疑似失效，
  记入 log_changes 交人工复核，不自动删除（用例仍在失败）。

阈值见 blacklist_common.ADD_THRESHOLD / REMOVE_THRESHOLD。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import List, Optional, Tuple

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
        rec["log"] = c.get("log", "")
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
              ops=None, api_names=None, include_in_index=False):
    """加入准出判定。

    include_in_index=False（默认）：黑名单 U 内 nodeid 跳过。
    include_in_index=True：连黑名单 U 内 nodeid 也判，用来识别「分类变化」
    （log_changed 场景：nodeid 仍在失败但错误归类变了）。
    """
    thresholds = thresholds or bc.THRESHOLDS
    series = _series_map(records, "full")

    # 各平台本次实际可用的全量 run 轮次：窗口不足时按实际轮次判定（至少 1）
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
        if not include_in_index and nid in index:   # 默认跳过黑名单内 nodeid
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
    filtered_count = 0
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
        # 2. 统一分类引擎：classify_by_rules 只查 routing（自包含，不依赖上游）
        rule = bc.classify_by_rules(nid, log, ops, api_names)

        if rule is None:
            # ⛔️ routing 全没命中：这条失败不属于黑名单机制的范围
            # （flaky / fixture / 测试本身崩了）→ 过滤，不算 pending
            filtered_count += 1
            continue

        # ── 加入阈值判定（连续失败次数）─────────────────────────────
        cf, _ = bc.consecutive_tail(
            _statuses(series.get((nid, platform), [])), "failed")
        need = min(thresholds.get(rule.category, bc.ADD_THRESHOLD),
                   max(1, len(windows.get(platform, ()))))
        if cf < need:
            continue  # flaky，连续失败次数不够
        if nid in added_nids:
            continue
        added_nids.add(nid)

        # ── 结构型命中但无真实 log 也无 group 定位 ──────────────────
        # matched_op is not None → ops_aclnn 命中，要自动创建 unsupported_aclnn_<Op> 分组
        # matched_op is None     → 真·无法定位（既无 log 也无 group）→ 过滤
        if rule.group_log is None and rule.group is None:
            if rule.matched_op is None:
                filtered_count += 1
                continue
            # 有 matched_op：构造 category 已由 classify_by_rules 设为 "aclnnXxx not supported"
            # group_log 保持 None（不造 log 字符串），靠 matched_op 让 reconcile 创建新 entry

        # ── RuleResult → 入队字段 ───────────────────────────────────
        # routing groups[] 命中 → group_log = routing log[] 元素（= 上游 conf 真实元素）→ 归已有分组
        # routing rules[] api_aten_temporary 命中 → group 存在 → 归 temporary 的 issue 分组
        # routing rules[] ops_aclnn 命中 → matched_op 存在 → 创建新 entry（log[] 为空）
        group_log = rule.group_log
        target_group = rule.group
        matched_op = rule.matched_op
        new_group = (group_log is None and target_group is None and matched_op is not None)
        matched_by = rule.rule_name if rule.rule_name else (
            "issue_group" if target_group else "routing")

        add.append({
            "nodeid": nid,
            "target_file": rule.target_file,
            "log": log,
            "group_log": group_log,
            "category": rule.category,
            "cann": bc.compose_cann({
                p: latest[(nid, p)][1].get("log", "")
                for p in PLATFORMS if (nid, p) in latest
            }),
            "issue": rule.issue,
            "new_group": new_group,
            "matched_by": matched_by,
            **({"target_group": target_group} if target_group else {}),
            **({"matched_op": matched_op} if matched_op else {}),
        })
    judge_add.filtered_count = filtered_count
    return add, pending, annotated


def judge_remove(index, records, thresholds=None,
                 enforce_issue_closed: bool = False, type_a_entries=None,
                 log_changes: Optional[list] = None) -> Tuple[list, list]:
    """删减准出判定。

    单平台「可删」= passed / No testcase in XML / skipped（本次未执行，无需看护）；
    双平台可删 -> remove；仅单平台 passed -> move_passed（只维护 passed_a3/a5 标注，
    失败条目仍保留）。platform_passed_diff 内的条目同样参与判定。

    除 status 外，对 failed 的观测额外做日志校验（同因/异因/未知）：
      same      —— 仍命中原分组 log，维持「仍失败」；
      different —— 不再命中原分组，旧分组疑似失效，记入 log_changes 交人工复核
                   （不因此自动删除：用例仍在失败，直接删会变成未豁免失败）；
      unknown   —— 无日志或 conf 无可比 log（temporary/running_skiped），保守按仍失败。
    type_a_entries 为空时退化为纯 status 判定（log_changes 不产出）。
    """
    thresholds = thresholds or bc.REMOVE_THRESHOLDS
    series = _series_map(records, "patrol")
    expected = (bc.expected_logs_by_nodeid(type_a_entries)
                if type_a_entries is not None else None)
    by_nid: dict = {}
    for (nid, platform), recs in series.items():
        by_nid.setdefault(nid, {})[platform] = recs

    remove: list = []
    moved: list = []
    for nid, plats in by_nid.items():
        meta = index.get(nid)
        if meta is None:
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
            # 最新一次观测是 skipped：用例本次未执行，同样不需要黑名单看护
            skipped_ok = (bool(recs) and not missing[platform]
                          and bc.is_skipped(recs[-1].get("status", "")))
            ok[platform] = passed_ok or missing[platform] or skipped_ok
            state[platform] = ("missing" if missing[platform]
                               else ("passed" if passed_ok
                                     else ("skipped" if skipped_ok else "")))
            # 日志校验：仅对「本次失败」的观测做同因/异因判断
            last = recs[-1] if recs else None
            if (expected is not None and last is not None
                    and bc.is_failed(last.get("status", ""))
                    and not missing[platform]):
                verdict = bc.compare_failure_log(
                    last.get("log", ""), expected.get(nid))
                if verdict == bc.LOG_DIFFERENT and log_changes is not None:
                    log_changes.append({
                        "nodeid": nid,
                        "platform": platform,
                        "source_file": meta["file"],
                        "category": cat,
                        "log_snippet": bc.bounded_snippet(last.get("log", "")),
                    })
        if cat in (bc.CATEGORY_DEVICE, bc.CATEGORY_CANN) and enforce_issue_closed:
            # §6.2：device/cann 类额外校验 issue 已关闭
            # TODO(§9.4)：实现 issue 关闭状态查询（gitcode/gh api），当前 stub 不校验
            pass
        if ok.get("a3") and ok.get("a5"):
            gone = missing.get("a3") or missing.get("a5")
            both_passed = (state.get("a3") == "passed"
                           and state.get("a5") == "passed")
            reason = ("用例不存在（No testcase in XML）" if gone
                      else ("双平台连续通过" if both_passed
                            else "双平台无需看护（passed/skipped）"))
            remove.append({"nodeid": nid, "source_file": meta["file"],
                           "reason": reason})
        elif state.get("a3") == "passed":
            # 仅标注平台差异：失败条目保留（a5 仍失败），只把 nodeid 记入 passed_a3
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
    log_changes: list = []
    remove, moved = judge_remove(index, records, type_a_entries=type_a_entries,
                                 log_changes=log_changes)
    print(json.dumps({"add": add, "annotated": annotated, "remove": remove,
                      "move_passed": moved, "new_class_pending": pending,
                      "log_changed": log_changes},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()