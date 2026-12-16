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
import re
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
        matched_op = a.get("matched_op")
        ent = by_log.get(glog) if glog else None
        if ent is None and glog and ("{var}" in glog or "{dtype}" in glog or "{op}" in glog):
            # 占位符 glog（来自 routing conf groups[]）：
            # 上游 conf log[] 存的是具体字符串，dict 精确查不到
            # 改用 regex search 上游每条 entry 的 log[] 元素
            # 先 re.split 保留占位符段，逐段 escape + 占位符 → (.+)
            parts = re.split(r"(\{(?:var|dtype|op)\})", glog)
            regex_str = "".join(
                "(.+)" if (p.startswith("{") and p.endswith("}")) else re.escape(p)
                for p in parts
            )
            pat = re.compile(regex_str)
            for real_ent in data:
                for real_log in real_ent.get("log", []) or []:
                    if pat.search(real_log):
                        ent = real_ent
                        break
                if ent is not None:
                    break
        if ent is None:
            if a.get("new_group") and matched_op:
                # ops_aclnn 结构型命中：创建新 entry，log[] 为空（引擎不造 log 字符串）
                # 按 category 二次去重（同一个算子只建一条 entry，多个 nodeid 共用）
                ent = None
                for e in data:
                    if e.get("category") == a.get("category", ""):
                        ent = e
                        break
                if ent is None:
                    ent = {"log": [], "category": a.get("category", ""), "nodeids": {}}
                    data.append(ent)
                    created += 1
            elif a.get("new_group") and glog:
                ent = {"log": [glog], "category": a.get("category", ""), "nodeids": {}}
                data.append(ent)
                by_log[glog] = ent
                created += 1
            else:
                skipped.append(a["nodeid"])
                continue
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
    """应用候选到 conf 副本并输出 unified diff（空变更 → 不产文件）。

    按 conf 文件拆 patch：patch_out 是一个目录，每个上游 conf 文件
    （dtype/hardware/temporary/platform）产出独立 .patch 文件，
    同目录下产 summary.json 汇总。running_skiped 不产 patch（交人工）。

    返回 dict：patch_per_file (filename -> patch_path), applied_adds/removes/moves,
    new_groups, skipped_adds, skipped_removes, patch_bytes（总字节）。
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

    applied_adds, applied_removes, applied_moves = 0, 0, 0
    skipped = []
    new_groups = 0
    skipped_removes = []
    purged = {r["nodeid"] for r in remove}

    per_file_diffs: dict = {}   # filename -> list[str] (diff lines)
    per_file_stats: dict = {}   # filename -> {adds, removes, moves, bytes}

    for filename in sorted(files):
        if filename == bc.FILE_RUNNING_SKIPED:
            skipped_removes.extend(r["nodeid"] for r in removes_by.get(filename, []))
            continue
        path = os.path.join(conf_dir, filename)
        with open(path, encoding="utf-8", newline="") as f:
            raw = f.read()
        data = json.loads(raw)
        file_applied_adds = file_applied_removes = file_applied_moves = 0
        if filename == bc.FILE_PLATFORM:
            if filename in removes_by:
                n = _apply_removes(data, filename, removes_by[filename])
                applied_removes += n
                file_applied_removes += n
            if purged:
                for key in ("passed_a3", "passed_a5"):
                    data[key] = [n for n in data.get(key, []) if n not in purged]
            if moved:
                n = _apply_moves(data, moved)
                applied_moves += n
                file_applied_moves += n
        else:
            if filename in adds_by:
                n, sk, created = _apply_adds(data, filename, adds_by[filename])
                applied_adds += n
                new_groups += created
                skipped.extend(sk)
                file_applied_adds = n
            if filename in removes_by:
                n = _apply_removes(data, filename, removes_by[filename])
                applied_removes += n
                file_applied_removes = n
        new = _serialize_conf(filename, data)
        if new == raw:
            continue
        diff_lines = list(difflib.unified_diff(
            raw.splitlines(keepends=True), new.splitlines(keepends=True),
            fromfile=f"a/{CONF_REL_PREFIX}/{filename}",
            tofile=f"b/{CONF_REL_PREFIX}/{filename}", n=3))
        per_file_diffs[filename] = diff_lines
        per_file_stats[filename] = {
            "adds": file_applied_adds,
            "removes": file_applied_removes,
            "moves": file_applied_moves,
            "bytes": sum(len(l) for l in diff_lines),
        }

    # ── 写 patch_out 目录 ─────────────────────────────────────
    os.makedirs(patch_out, exist_ok=True)
    conf_dir_out = os.path.join(patch_out, "conf")
    os.makedirs(conf_dir_out, exist_ok=True)
    written_patches: dict = {}
    total_bytes = 0
    for filename, diff_lines in per_file_diffs.items():
        # 1. 加 patch 头部注释（用 # 开头，git apply 会跳过）
        stem = filename.replace(".json", "")
        comment = (
            f"# === Reconcile patch for {filename} ===\n"
            f"# 应用方式（在 Ascend/pytorch 仓库 ci-test 分支执行）：\n"
            f"#   git apply -p1 {stem}.patch\n"
            f"#   # 或先干跑检查：\n"
            f"#   git apply -p1 --check {stem}.patch\n"
            f"#   # 完整文件也在 conf/{filename}，可直接替换：\n"
            f"#   cp conf/{filename} .github/config/blacklist_testccases/conf/{filename}\n"
            f"#   # 应用后提交：\n"
            f"#   git add .github/config/blacklist_testccases/conf/{filename} && git commit -m \"chore(blacklist): reconcile update for {filename}\"\n"
            f"#\n"
        )
        text = comment + "".join(diff_lines)
        if text and not text.endswith("\n"):
            text += "\n"
        patch_path = os.path.join(patch_out, f"{stem}.patch")
        with open(patch_path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        written_patches[filename] = patch_path
        total_bytes += len(text)

        # 2. 额外产出 conf/ 目录下的完整 conf 文件
        #    重新 apply 一次拿 new（per_file_diffs 已经基于它算 diff 了）
        #    但我们需要重新 serialize——先快速重做一遍
        path = os.path.join(conf_dir, filename)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if filename == bc.FILE_PLATFORM:
            if filename in removes_by:
                _apply_removes(data, filename, removes_by[filename])
            if purged:
                for key in ("passed_a3", "passed_a5"):
                    data[key] = [n for n in data.get(key, []) if n not in purged]
            if moved:
                _apply_moves(data, moved)
        else:
            if filename in adds_by:
                _apply_adds(data, filename, adds_by[filename])
            if filename in removes_by:
                _apply_removes(data, filename, removes_by[filename])
        conf_path = os.path.join(conf_dir_out, filename)
        with open(conf_path, "w", encoding="utf-8", newline="") as f:
            f.write(_serialize_conf(filename, data))

    # summary.json 方便上游看每个 patch 的体量
    summary_path = os.path.join(patch_out, "summary.json")
    summary = {"patch_per_file": {
        fn: {"path": os.path.basename(p), **per_file_stats[fn]}
        for fn, p in written_patches.items()
    }}
    if os.path.exists(summary_path):
        with open(summary_path, encoding="utf-8") as f:
            try:
                existing = json.load(f)
            except Exception:
                existing = {}
    else:
        existing = {}
    existing.update({"patch_per_file": summary["patch_per_file"]})
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)

    return {"patch_dir": patch_out, "patch_per_file": {
        fn: {"path": path, **per_file_stats[fn]}
        for fn, path in written_patches.items()
    }, "applied_adds": applied_adds, "applied_removes": applied_removes,
            "applied_moves": applied_moves, "new_groups": new_groups,
            "skipped_adds": skipped, "skipped_removes": skipped_removes,
            "patch_bytes": total_bytes}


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


def _module_of(nodeid: str) -> str:
    """从 nodeid 提取 .py 文件路径（用于聚合视图）。"""
    import re as _re
    m = _re.search(r"(test/[^:]+\.py)", nodeid)
    return m.group(1) if m else nodeid.split("::")[0]


def _top_count(items, key_fn, top_n=10):
    """聚合统计并返回 (label, count) 列表，按 count 降序。"""
    from collections import Counter as _C
    c = _C(key_fn(i) for i in items)
    return c.most_common(top_n)


def _fmt_num(n: int) -> str:
    """千分位"""
    return f"{n:,}"


def _write_summary_md(add, remove, moved, modified, needs_review, pending,
                      annotated, u_size, out_dir,
                      patch_info=None, join_windows=None, patrol_runs=0):
    """按 4 条处理线汇总的对账报告。

    4 条线：
      ① 加入线    — judge_add，黑名单外 → 新 failed → add[]
      ② 删减线    — judge_remove，双平台通过/用例不存在/skipped → remove[]
      ③ 移动标注  — judge_remove 子线，仅单平台通过 → moved[]（进 platform_passed_diff.json）
      ④ 自动分类  — 3b，log_changed 自动处理：
                      命中 → 自动修改 modified[]（从旧 entry 挪到新 entry）
                      全 miss → needs_review[]（留人工确认）
    """
    lines = []
    add_n = len(add); rem_n = len(remove); mv_n = len(moved)
    mod_n = len(modified); nr_n = len(needs_review)
    pen_n = len(pending)
    net = add_n - rem_n

    # ---- 头部摘要卡 ----
    lines += ["## 黑名单自动对账报告", ""]
    lines += [
        "| 指标 | 值 | 归属处理线 |",
        "|------|-----|------------|",
        f"| 黑名单全集 U | {_fmt_num(u_size)} | — |",
        f"| 加入窗口 | {_window_text(join_windows)} × 阈值 failed≥{bc.ADD_THRESHOLD} | ① |",
        f"| 删减窗口 | blacklist-test × {patrol_runs} 轮，阈值 本次通过 | ② |",
        f"| **① 加入（新入黑名单）** | **+{_fmt_num(add_n)}** | ① |",
        f"| **② 删减（移出黑名单）** | **-{_fmt_num(rem_n)}** | ② |",
        f"| **净变更** | **{net:+}** | ①+② |",
        f"| **③ 移动标注** | +{_fmt_num(mv_n)} （仅补 platform_passed，失败条目保留） | ③ |",
        f"| **④ 自动分类** | 自动修改 {_fmt_num(mod_n)} · 留人工确认 {_fmt_num(nr_n)} | ④ |",
        f"| 自动应用率 | patch add={patch_info['applied_adds'] if patch_info else '-'} / "
        f"remove={patch_info['applied_removes'] if patch_info else '-'} | — |",
        f"| 新建分组 | {patch_info.get('new_groups', 0) if patch_info else 0} | ① |",
        f"| 仅标注不加入 | {_fmt_num(len(annotated))} | — |",
    ]
    lines += [""]

    # ---- 风险信号面板（自动检测）----
    warnings = []
    infos = []
    if patch_info:
        pb = patch_info.get("patch_bytes", 0)
        if pb > 500_000:
            warnings.append(f"补丁 {_fmt_num(pb)} bytes（>500KB），量异常大，建议分批应用")
    if rem_n > 0:
        xml_missing = sum(1 for r in remove if "No testcase in XML" in r.get("reason", ""))
        ratio = xml_missing / rem_n
        if ratio > 0.3:
            # 找出贡献最多 XML missing 的 .py 文件
            bad_modules = _top_count(
                [r for r in remove if "No testcase in XML" in r.get("reason", "")],
                lambda r: _module_of(r["nodeid"]), top_n=3,
            )
            top = "、".join(f"{m} ({_fmt_num(c)})" for m, c in bad_modules)
            warnings.append(
                f"删减中 {_fmt_num(xml_missing)} 条（{ratio:.0%}）是"
                f"'用例不存在'，疑似上游 XML 生成异常。集中在 {top}"
            )
    if pen_n > (add_n + rem_n) * 0.5:
        warnings.append(
            f"pending 新失败 {_fmt_num(pen_n)} 条 > 加入+删减总和的 50%，"
            f"自动分类覆盖 < {(add_n+rem_n)/pen_n:.0%}，建议人工介入下一轮"
        )
    if add_n > 0:
        new_grp = sum(1 for a in add if a.get("new_group"))
        if new_grp / add_n > 0.5:
            infos.append(
                f"加入侧 {_fmt_num(new_grp)}/{_fmt_num(add_n)}（{new_grp/add_n:.0%}）"
                f"是新建分组，不是往老分组追加"
            )
    if warnings:
        lines += ["### ⚠️ 风险信号", ""]
        for w in warnings:
            lines.append(f"- ⚠️ {w}")
        lines += [""]
    if infos:
        lines += ["### ℹ️ 提示", ""]
        for i in infos:
            lines.append(f"- ℹ️ {i}")
        lines += [""]

    if patch_info:
        pfs = patch_info.get("patch_per_file", {})
        lines += ["### 📦 补丁（按 conf 文件拆分）", ""]
        if pfs:
            lines += ["| 上游 conf | patch 文件 | 大小 | add | remove | move |",
                      "|-----------|-----------|-----:|----:|-------:|-----:|"]
            for fn, stats in sorted(pfs.items()):
                lines.append(
                    f"| `{fn}` | `{os.path.basename(stats['path'])}` | "
                    f"{_fmt_num(stats['bytes'])} | {stats.get('adds',0)} | "
                    f"{stats.get('removes',0)} | {stats.get('moves',0)} |")
        lines += [
            f"- 总大小：{_fmt_num(patch_info['patch_bytes'])} bytes",
            f"- 自动应用 add：{_fmt_num(patch_info['applied_adds'])}",
            f"- 自动应用 remove：{_fmt_num(patch_info['applied_removes'])}（含 platform 侧同步清理）",
            f"- 自动应用 move（平台通过标注）：{_fmt_num(patch_info['applied_moves'])}",
            f"- 新建分组：{patch_info.get('new_groups', 0)}",
            f"- 跳过（需人工）：add {_fmt_num(len(patch_info['skipped_adds']))}，"
            f"remove {_fmt_num(len(patch_info.get('skipped_removes', [])))}",
            "",
            "**应用方式**（在上游仓库执行，不在本仓库）：",
            "",
            "```bash",
            "# 方式 A：直接用完整文件替换（推荐，制品里 out/patches/conf/ 有完整 conf）",
            "git clone git@code.com:Ascend/pytorch.git",
            "cd pytorch && git checkout ci-test",
            "# 从 artifact 下载 conf/ 目录，然后：",
            "cp conf/*.json .github/config/blacklist_testccases/conf/",
            "git diff .github/config/blacklist_testccases/conf/",
            "git add .github/config/blacklist_testccases/conf/",
            'git commit -m "chore(blacklist): reconcile run no.xxx"',
            "git push",
            "",
            "# 方式 B：patch 文件应用（每个 patch 顶部注释自带命令）",
            "git apply -p1 out/patches/dtype_unsupported_testcases.patch",
            "git apply -p1 out/patches/hardware_unsupported_testcases.patch",
            "# 或先干跑检查：",
            "git apply -p1 --check out/patches/temporary_skiped_grouped.patch",
            "",
            "# 方式 C：通过 workflow_dispatch 直接推上游（本仓库手动触发时勾选 push_to_upstream）",
            "#   需要在本仓库 secrets 里配置 UPSTREAM_PUSH_TOKEN（Ascend/pytorch 写权限 PAT）",
            "```",
            "",
            "**running_skiped_testcases.json 的改动**不产 patch（结构复杂，补丁易改错），需手动删除对应 nodeid。",
            "",
        ]

    # ---- ① 加入线 ----
    if add:
        lines += ["## ① 加入线（新入黑名单）", ""]
        lines += ["判定：黑名单外 nodeid → 新 full run 连续 failed ≥ 阈值 → classify_by_rules 命中 entry", ""]
        lines += ["**按 category**", ""]
        lines += ["| category | 数量 | 占比 |", "|----------|-----:|-----:|"]
        for k, v in _top_count(add, lambda a: a.get("category", "?"), top_n=10):
            lines.append(f"| {k} | {_fmt_num(v)} | {v/add_n:.0%} |")
        lines += [""]
        lines += ["**按 target_file**", ""]
        lines += ["| 目标文件 | 数量 |", "|----------|-----:|"]
        for k, v in _top_count(add, lambda a: a.get("target_file", "?"), top_n=10):
            lines.append(f"| `{k}` | {_fmt_num(v)} |")
        lines += [""]
        lines += ["**按 group_log Top 10（错误指纹）**", ""]
        lines += ["| group_log | 数量 |", "|-----------|-----:|"]
        for k, v in _top_count(add, lambda a: (a.get("group_log") or "—")[:80], top_n=10):
            lines.append(f"| `{k}` | {_fmt_num(v)} |")
        lines += [""]
        lines += ["**按 .py module Top 10（哪些测试文件新增最多）**", ""]
        lines += ["| .py file | 新增数 |", "|----------|------:|"]
        for k, v in _top_count(add, lambda a: _module_of(a["nodeid"]), top_n=10):
            lines.append(f"| `{k}` | {_fmt_num(v)} |")
        lines += [""]

    # ---- ② 删减线 ----
    if remove:
        lines += ["## ② 删减线（移出黑名单）", ""]
        lines += ["判定：黑名单内 nodeid → 本次 patrol run 双平台通过 / 用例不存在 / skipped", ""]
        lines += ["**按 reason**", ""]
        lines += ["| 原因 | 数量 | 占比 |", "|------|-----:|-----:|"]
        for k, v in _top_count(remove, lambda r: r.get("reason", "?"), top_n=10):
            lines.append(f"| {k} | {_fmt_num(v)} | {v/rem_n:.0%} |")
        lines += [""]
        if patch_info and patch_info.get("skipped_removes"):
            lines += [
                "**注**：`running_skiped_testcases.json` 里的 remove（",
                f"{_fmt_num(len(patch_info['skipped_removes']))} 条）不在 patch 里，需手动处理。",
                "",
            ]
        lines += [""]
        lines += ["**按 source_file**", ""]
        lines += ["| 源文件 | 数量 |", "|--------|-----:|"]
        for k, v in _top_count(remove, lambda r: r.get("source_file", "?"), top_n=10):
            lines.append(f"| `{k}` | {_fmt_num(v)} |")
        lines += [""]
        lines += ["**按 .py module Top 10（哪些测试文件消失最多）**", ""]
        lines += ["| .py file | 删减数 |", "|----------|------:|"]
        for k, v in _top_count(remove, lambda r: _module_of(r["nodeid"]), top_n=10):
            lines.append(f"| `{k}` | {_fmt_num(v)} |")
        lines += [""]

    # ---- ③ 移动标注线（②的子线）----
    if moved:
        from collections import Counter
        lines += ["## ③ 移动标注线（②的子线：仅单平台通过）", ""]
        lines += ["判定：黑名单内 nodeid → 本次仅 A3 或仅 A5 通过，另一平台仍 failed", ""]
        pc = Counter(m.get("platform", "?") for m in moved)
        lines += ["| platform | 数量 |", "|-----------|-----:|"]
        for p, c in sorted(pc.items()):
            lines.append(f"| {p} | {_fmt_num(c)} |")
        lines += [""]

    # ---- ④ 自动分类（log_changed 自动处理）----
    if modified or needs_review:
        lines += ["## ④ 自动分类（日志变化自动处理）", ""]
        lines += [
            "判定：黑名单内 nodeid → 本次仍 failed 但日志变了（LOG_DIFFERENT / LOG_UNKNOWN 漏网）。",
            "用新日志跑 classify_by_rules → 命中则自动挪，全 miss 则留人工确认。",
            "",
        ]
        if modified:
            lines += ["### 自动修改（已进 patch）", ""]
            lines += ["| nodeid | 旧 file | 旧 category | 新 file | 新 category |",
                      "|--------|---------|------------|---------|------------|"]
            for m in modified[:30]:
                lines.append(
                    f"| `{m['nodeid']}` ← `{m['source_file']}` / {m['old_category']} → "
                    f"`{m['target_file']}` / {m['new_category']} |")
            if len(modified) > 30:
                lines.append(f"| …共 {_fmt_num(len(modified))} 条，完整明细见 candidates.json | | | | |")
            lines += [""]
        if needs_review:
            lines += ["### 留人工确认（needs_review）", ""]
            lines += [
                f"**{_fmt_num(len(needs_review))} 条** nodeid：新日志全 miss routing 分类。",
                f"可能原因：问题性质变了（原来 dtype/hardware 不支持 → 现在 flaky / 精度 bug）。",
                f"需人工决定：删 nodeid（问题已消失）或补路由规则重新归类。",
                "",
            ]
            lines += ["| nodeid | 旧 file | 旧 category | 新日志（前 100 字） | 旧 log 组 |",
                      "|--------|---------|------------|--------------------|----------|"]
            for nr in needs_review[:20]:
                new_log = (nr.get("log_snippet", "") or "")[:100].replace("|", "∣")
                old_log = (nr.get("old_log_group") or ["—"])[0]
                if len(old_log) > 80:
                    old_log = old_log[:80] + "…"
                lines.append(
                    f"| `{nr['nodeid']}` | `{nr.get('source_file','')}` | {nr.get('old_category','')} | "
                    f"`{new_log}` | `{old_log}` |")
            if len(needs_review) > 20:
                lines.append(f"| …共 {_fmt_num(len(needs_review))} 条，完整明细见 candidates.json | | | | |")
            lines += [""]

    # ---- 其他 ----
    if pending or annotated or (patch_info and patch_info.get("skipped_adds")) or (patch_info and patch_info.get("skipped_removes")):
        lines += ["## 其他（不在 patch 里）", ""]
        lines += ["| 类别 | 数量 | 含义 | 处理方式 |", "|------|-----:|------|---------|"]
        if pending:
            lines.append(f"| **new_class_pending** | {_fmt_num(len(pending))} | 新失败，routing 未命中任何规则 → 已被引擎过滤 | 通常忽略；如确认应加黑名单，上游 conf 加 entry 后重跑 |")
        if patch_info and patch_info.get("skipped_adds"):
            lines.append(f"| **skipped_adds** | {_fmt_num(len(patch_info['skipped_adds']))} | 引擎识别到 add 候选但没自动入 patch | 手动加入上游 conf |")
        if patch_info and patch_info.get("skipped_removes"):
            lines.append(f"| **skipped_removes** | {_fmt_num(len(patch_info['skipped_removes']))} | running_skiped_testcases.json remove（结构复杂，补丁易改错） | 手动从 running_skiped 删除对应 nodeid |")
        if annotated:
            lines.append(f"| **仅标注不加入** | {_fmt_num(len(annotated))} | CUDA 专属 / 滞后解耦文件 | 不进黑名单 |")
        lines += [""]

    # ---- 附录：Top 20 样本 ----
    if add:
        lines += ["### 📎 附录：加入 Top 20 样本（完整明细见 candidates.json）", ""]
        for a in add[:20]:
            how = "指定分组" if a.get("target_group") else ("新建分组" if a.get("new_group") else "已有分组")
            lines.append(f"- `{a['nodeid']}` → {a.get('category','?')} `{a.get('target_file','')}` · {how}")
        lines += [""]
    if remove:
        lines += ["### 📎 附录：删减 Top 20 样本（完整明细见 candidates.json）", ""]
        for r in remove[:20]:
            lines.append(f"- `{r['nodeid']}` ← `{r.get('source_file','')}` · {r.get('reason','')}")
        lines += [""]

    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "summary.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _auto_modify(nid: str, old_file: str, old_cat: str,
                 result, modified: list, remove: list, add: list) -> None:
    """把 nodeid 从旧 entry 挪到新 entry（自动修改线的原子操作）。

    - modified[] 记录旧→新（供 summary 展示）
    - remove[] 补一条：从旧 entry 删
    - add[]    补一条：进新 entry
    调用方负责保证：分类真的变了（new_file/new_cat ≠ old_file/old_cat）。
    """
    new_file = result.target_file
    new_cat = result.category
    if new_file == old_file and new_cat == old_cat:
        return   # 分类没变，跳过
    modified.append({
        "nodeid": nid,
        "source_file": old_file,
        "old_category": old_cat,
        "target_file": new_file,
        "new_category": new_cat,
    })
    if not any(r["nodeid"] == nid for r in remove):
        remove.append({
            "nodeid": nid, "source_file": old_file,
            "reason": f"分类变化：{old_cat} → {new_cat}",
        })
    if not any(a["nodeid"] == nid for a in add):
        add.append({
            "nodeid": nid, "target_file": new_file,
            "category": new_cat,
            "target_group": getattr(result, "group", None),
            "group_log": getattr(result, "group_log", None),
            "matched_op": getattr(result, "matched_op", None),
            "issue": getattr(result, "issue", ""),
        })


def main() -> None:
    p = argparse.ArgumentParser(description="黑名单对账引擎（纯分析）")
    p.add_argument("--parsed", required=True)
    p.add_argument("--upstream-conf-dir", required=True,
                   help="运行时拉取的上游 conf 目录（fetch_upstream.py --fetch-conf）")
    p.add_argument("--out", default="out")
    p.add_argument("--patch-out", default="out/patches",
                   help="按 conf 文件拆分的补丁输出目录")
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

    # 3b. 自动分类：覆盖两类 nodeid
    #     (A) log_changed — judge_remove 发现「旧 entry log[] 和新日志不一样」（LOG_DIFFERENT）
    #         → 分类变了，用新日志跑 classify_by_rules 判
    #     (B) 漏网 nodeid — expected_logs 为空的（temporary / running_skiped / entry log 本身为空）
    #         → 永远是 LOG_UNKNOWN，不会进 log_changed
    #         → 额外扫描一遍：failed 的就跑 classify_by_rules，命中明确 entry → 自动挪
    #         → 没命中 → 不动（保持原样）
    #
    #     两者统一处理：classify_by_rules(new_log)
    #       ├─ 命中 routing groups[] 已有 entry → 自动修改（旧删 + 新加）
    #       └─ 全 miss
    #            (A) log_changed 的 → 问题性质变了，留人工确认 needs_review
    #            (B) 漏网的 → 不动（temporary / 空 log 本就没分类，不触发删除）
    modified: list = []
    needs_review: list = []   # 全 miss 且原来有明确 log 组的 → 留人工
    ops_list = bc.load_ops()
    api_list = bc.load_api_aten_names()
    expected_logs = bc.expected_logs_by_nodeid(type_a_entries)
    remove_nids = {r["nodeid"] for r in remove}
    handled_nids: set = set()   # 已被（A）log_changed 处理过的 nodeid

    # ---- (A) LOG_DIFFERENT 的 nodeid ----
    for lc in log_changes:
        nid = lc["nodeid"]
        if nid in remove_nids:
            continue
        old_meta = index.get(nid)
        if old_meta is None:
            continue
        old_file = old_meta.get("file", "")
        old_cat = old_meta.get("category", "")
        msg = lc.get("log_snippet", "")
        result = bc.classify_by_rules(nid, msg, ops=ops_list, api_names=api_list)
        handled_nids.add(nid)
        if result is None or result.target_file is None:
            # 全 miss → 问题性质变了，留人工确认
            needs_review.append({
                "nodeid": nid,
                "source_file": old_file,
                "old_category": old_cat,
                "log_snippet": msg,
                "old_log_group": expected_logs.get(nid, []),
            })
        else:
            _auto_modify(nid, old_file, old_cat, result, modified, remove, add)

    # ---- (B) 漏网 nodeid：expected_logs 为空 + failed → 跑 classify_by_rules ----
    # 这些 nodeid 不会产生 LOG_DIFFERENT（expected_logs 为空 → LOG_UNKNOWN）
    # 包括：temporary / running_skiped / entry log[] 本身为空
    nid_to_log = {}
    for rec in records:
        if rec.get("status") != "failed":
            continue
        nid = rec["nodeid"]
        if nid in nid_to_log:
            continue
        if nid not in index:
            continue
        if nid in remove_nids or nid in handled_nids:
            continue
        # 只挑 expected_logs 为空的（有 expected 的已经被 (A) 处理了）
        if nid in expected_logs and expected_logs.get(nid):
            continue
        log_snip = bc.bounded_snippet(rec.get("log", ""))
        if log_snip:
            nid_to_log[nid] = log_snip

    for nid, msg in nid_to_log.items():
        old_meta = index.get(nid)
        old_file = old_meta.get("file", "")
        old_cat = old_meta.get("category", "")
        result = bc.classify_by_rules(nid, msg, ops=ops_list, api_names=api_list)
        if result is None or result.target_file is None:
            # 全 miss → 不动（temporary/空log 本就没分类，不自动删不自动加）
            continue
        # 命中明确 entry → 自动挪（从 temporary / 空 log entry → 进明确的 dtype/hardware entry）
        handled_nids.add(nid)
        _auto_modify(nid, old_file, old_cat, result, modified, remove, add)

    log_changes = needs_review   # 现在只剩 (A) 全 miss 需人工；(B) 全 miss 的保持不动

    # 4. 候选制品（人工消费；本仓库不落盘黑名单）
    candidates = {"add": add, "annotated": annotated, "remove": remove,
                  "move_passed": moved, "new_class_pending": pending,
                  "log_changed": log_changes, "modified": modified}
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
                     "modified": len(modified),
                     "annotated": len(annotated),
                     "window_records": len(records),
                     "patch": patch_info}
    with open(os.path.join(a.out, "audit_preview.json"), "w", encoding="utf-8") as f:
        json.dump(audit_preview, f, ensure_ascii=False, indent=2)
    _write_summary_md(add, remove, moved, modified, log_changes, pending,
                      annotated, u_size, a.out, patch_info,
                      join_windows, patrol_runs)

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
