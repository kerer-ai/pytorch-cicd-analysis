# -*- coding: utf-8 -*-
"""黑名单动态管理（自动加入 + 自动删减）共享模块。

提供黑名单三类文件的加载与序列化（类型 A 保持字节级 roundtrip）、全集 U 与
索引构建、日志分组匹配（log 数组整串相等 / 片段包含）与词表粗分、状态序列与
连续计数等基础能力。

本文件被 fetch_upstream / parse_and_classify / judge / reconcile 共同引用，
只依赖标准库，无第三方依赖。

黑名单数据源（重构后）：本仓库不保存黑名单副本；U / 索引 / 日志匹配库
每轮运行时从上游 ci-test conf 拉取（fetch_upstream.py --fetch-conf），
本模块的 *_dir 参数一律指向该运行时目录。serialize_type_a / roundtrip_check_type_a
用于生成与上游格式一致的 patch。
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple

# ---------------------------------------------------------------------------
# category 枚举（§1.4）
# ---------------------------------------------------------------------------
CATEGORY_DTYPE = "dtype not supported"      # 算子未实现某 dtype
CATEGORY_DEVICE = "device not supported"    # DT_DOUBLE/DT_COMPLEX 硬件不支持
CATEGORY_CANN = "cann not supported"        # contiguous / 维度等 CANN 限制
CATEGORY_TEMP = "temporarily skipped"       # 临时跳过

# 加入线：上游 test-reports 制品仅保留 7 天，且最近常只有 1 次可用全量 run，
# 因此窗口取 1：7 天内最近一次 run failed 即准入。nightly 自身带重试，
# 单次通过即可信，不再要求跨轮累积。
RECENT_RUNS = 1
ADD_THRESHOLD = RECENT_RUNS
# 上游制品保留期，run 查找只在该时间窗内进行（更早的制品已过期）。
RUN_LOOKBACK_DAYS = 7
# 删减线：blacklist-test 由本流水线每轮触发，以「本次 run」的结果为准，
# 不做多轮累积，因此阈值恒为 1（本次 a3/a5 均 passed 即 remove）。
REMOVE_THRESHOLD = 1
THRESHOLDS = {
    CATEGORY_DTYPE: ADD_THRESHOLD,
    CATEGORY_DEVICE: ADD_THRESHOLD,
    CATEGORY_CANN: ADD_THRESHOLD,
    CATEGORY_TEMP: ADD_THRESHOLD,
}
REMOVE_THRESHOLDS = {
    CATEGORY_DTYPE: REMOVE_THRESHOLD,
    CATEGORY_DEVICE: REMOVE_THRESHOLD,
    CATEGORY_CANN: REMOVE_THRESHOLD,
    CATEGORY_TEMP: REMOVE_THRESHOLD,
}

# issue 默认映射（对齐 conf/unsupported_log.json 的 category_issues；§9.4 待确认）
ISSUE_BY_CATEGORY = {
    CATEGORY_DTYPE: "https://gitcode.com/Ascend/pytorch/issues/5315",
    CATEGORY_DEVICE: "https://gitcode.com/Ascend/pytorch/issues/5314",
    CATEGORY_CANN: "https://gitcode.com/Ascend/pytorch/issues/5315",
}

# ---------------------------------------------------------------------------
# 黑名单文件清单（§1.2）
# ---------------------------------------------------------------------------
FILE_DTYPE = "dtype_unsupported_testcases.json"      # 类型 A
FILE_HARDWARE = "hardware_unsupported_testcases.json"  # 类型 A
FILE_TEMP = "temporary_skiped_grouped.json"           # 类型 B
FILE_PLATFORM = "platform_passed_diff.json"           # 类型 C
FILE_RUNNING_SKIPED = "running_skiped_testcases.json"  # 类型 D（nodeid -> {reason}）

# 参与日志匹配与补丁改写的类型 A 文件。
TYPE_A_FILES = (FILE_DTYPE, FILE_HARDWARE)
# running_skiped 为 nodeid -> {reason} 的字典，只参与 U + 索引，改写交人工。
ALL_FILES = (FILE_DTYPE, FILE_HARDWARE, FILE_TEMP, FILE_PLATFORM,
             FILE_RUNNING_SKIPED)

# ---------------------------------------------------------------------------
# §5 日志匹配词表（顺序子串匹配，命中即返回；行内任一关键词命中即返回该行 category）
# 仅在日志分组匹配未命中时用作「新类」候选分类（hit=False，不自动建组）。
# 大小写不敏感（对齐仓库 unsupported_log.json 的匹配惯例）。
# ---------------------------------------------------------------------------
WORD_TABLE: List[Tuple[Tuple[str, ...], str]] = [
    (("DT_DOUBLE", "DT_COMPLEX", "float64", "Complex"), CATEGORY_DEVICE),
    (("not implemented for DT_",), CATEGORY_DTYPE),
    (("contiguous", "memory format", "preserve_format"), CATEGORY_CANN),
    (("dtype mismatch", "dtype of", "incorrect dtype"), CATEGORY_DTYPE),
    (("larger than 8 dimensions", "dimension"), CATEGORY_CANN),
    (("scalar_type:", "dtype support list"), CATEGORY_DTYPE),
]

# 失败状态归一化（制品里 Go 侧同时统计 failed / errors 两种）
FAILED_STATUSES = ("failed", "errors", "error")
# 跳过不算失败：用例本次未执行（测试自身 skip 装饰器等），不需要黑名单看护。
SKIPPED_STATUSES = ("skipped", "skip")

# blacklist-test 中「nodeid 找不到对应用例」的哨兵消息（status=error），
# 说明上游用例被改名/删除，黑名单条目应剔除（不做连续通过累计）。
NO_TESTCASE_MSG = "No testcase in XML"

# ---------------------------------------------------------------------------
# 本仓库自带配置（非上游 conf）：ops / api-ATen 清单、报错路由规则
# ---------------------------------------------------------------------------
REPO_CONF_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "conf")
FILE_OPS = "disabled_ops.json"
FILE_API_ATEN = "disabled_api_aten.json"
FILE_ROUTING = "error_routing.json"

_ROUTING_CACHE: dict = {}


def load_routing(conf_dir: Optional[str] = None) -> dict:
    """读取 error_routing.json（按目标文件分组的报错路由）。

    结构：
      skip_rules: 可选；nodeid 路径规则（当前配置未启用，命中仅标注）
      files: 以目标 conf 文件名称为 key，key 顺序即匹配优先级；
             value = {category 默认分类, rules: [{type/keywords/regex/source/group_log}]}
      rule.type: keywords / regex / api_aten / ops
    """
    path = os.path.join(conf_dir or REPO_CONF_DIR, FILE_ROUTING)
    if path not in _ROUTING_CACHE:
        _ROUTING_CACHE[path] = load_json(path)
    return _ROUTING_CACHE[path]


# ---------------------------------------------------------------------------
# 基础 JSON 读写
# ---------------------------------------------------------------------------
def load_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def normalize_logs(value) -> List[str]:
    """把 conf 的 log 字段归一化为字符串列表（兼容旧的单字符串写法）。

    上游现格式：log 为数组，一个元素代表一条观测到的错误；元素里用 `|`
    连接多个片段时，表示同一错误消息里必须同时出现这些片段。
    """
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [x for x in value if isinstance(x, str) and x]
    return []


# ---------------------------------------------------------------------------
# 类型 A 序列化（§1.3 字节级 roundtrip 硬约束）
#
# 输出格式（非标准 json.dump(indent=2)）：
#   [
#     {
#       "log": [
#         "...",
#         "..."
#       ],
#       "category": "...",
#       "nodeids": {
#         "nodeid": {"cann": "", "issue": "..."},
#         ...
#       }
#     },
#     ...
#   ]
# 顶层 `[`；entry `{` 缩进 2；key 缩进 4；log 元素与 nodeid 缩进 6；
# 内层 {cann, issue} 单行（json.dumps 默认分隔符）；空数组写作两行 `[` + `],`；
# 文件末尾 `]\n`。key 顺序沿用原文件（log, category, nodeids）。
# ---------------------------------------------------------------------------
def serialize_type_a(entries: Iterable[dict]) -> str:
    entries = list(entries)
    if not entries:
        return "[]\n"
    lines: List[str] = ["["]
    n = len(entries)
    for i, ent in enumerate(entries):
        lines.append("  {")
        keys = list(ent.keys())
        for k, key in enumerate(keys):
            last = k == len(keys) - 1
            if key == "log":
                logs = normalize_logs(ent.get("log"))
                lines.append('    "log": [')
                for j, item in enumerate(logs):
                    comma = "," if j < len(logs) - 1 else ""
                    lines.append("      " + json.dumps(item, ensure_ascii=False) + comma)
                lines.append("    ]" + ("" if last else ","))
            elif key == "nodeids":
                lines.append('    "nodeids": {')
                nodeids = ent.get("nodeids") or {}
                nids = list(nodeids.keys())
                for j, nid in enumerate(nids):
                    comma = "," if j < len(nids) - 1 else ""
                    meta = json.dumps(nodeids[nid], ensure_ascii=False)  # {"cann": "...", "issue": "..."}
                    lines.append("      " + json.dumps(nid, ensure_ascii=False) + ": " + meta + comma)
                lines.append("    }" + ("" if last else ","))
            else:
                lines.append("    " + json.dumps(key, ensure_ascii=False) + ": "
                             + json.dumps(ent[key], ensure_ascii=False)
                             + ("" if last else ","))
        lines.append("  }" + ("," if i < n - 1 else ""))
    lines.append("]")
    return "\n".join(lines) + "\n"


def load_type_a(config_dir: str) -> List[Tuple[str, List[dict]]]:
    """返回 [(filename, entries), ...]，仅含存在的文件。"""
    out: List[Tuple[str, List[dict]]] = []
    for filename in TYPE_A_FILES:
        path = os.path.join(config_dir, filename)
        if os.path.exists(path):
            out.append((filename, load_json(path)))
    return out


def roundtrip_check_type_a(config_dir: str) -> None:
    """§1.3 强制校验：读入 → 写出 字节级一致，不一致抛 ValueError。"""
    for filename, entries in load_type_a(config_dir):
        path = os.path.join(config_dir, filename)
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        reserialized = serialize_type_a(entries)
        if reserialized != raw:
            raise ValueError(
                "roundtrip mismatch in %s: serialize(parse(x)) != x" % filename
            )


# ---------------------------------------------------------------------------
# 全集 U 与索引（§7 collect_nodeids / 一致性校验）
# ---------------------------------------------------------------------------
def collect_nodeids(config_dir: str) -> set:
    """生成全集 U：类型 A nodeids + 类型 B nodes + 类型 C passed_a3/a5 + running_skiped。"""
    nodeids: set = set()
    cfg_dir = config_dir
    for filename in ALL_FILES:
        path = os.path.join(cfg_dir, filename)
        if not os.path.exists(path):
            continue
        data = load_json(path)
        if filename in TYPE_A_FILES:
            for ent in data:
                nodeids.update(ent.get("nodeids", {}).keys())
        elif filename == FILE_TEMP:
            for g in data.get("groups", []):
                nodeids.update(g.get("nodes", []))
        elif filename == FILE_PLATFORM:
            nodeids.update(data.get("passed_a3", []))
            nodeids.update(data.get("passed_a5", []))
        elif filename == FILE_RUNNING_SKIPED:
            nodeids.update(data.keys())
    return nodeids


def build_index_from_data(type_a_entries: List[Tuple[str, List[dict]]],
                          temp_data: Optional[dict] = None,
                          platform_data: Optional[dict] = None,
                          running_skip_data: Optional[dict] = None) -> dict:
    """从已加载的 conf 数据构建 nodeid -> {"file", "category", "issue"} 索引。

    数据来自运行时拉取的上游 conf（fetch_upstream.py --fetch-conf），
    本仓库不再维护黑名单静态副本；build_index(dir) 是本函数的按目录加载版。
    """
    index: dict = {}
    for filename, entries in type_a_entries:
        for ent in entries:
            cat = ent.get("category", "")
            for nid, meta in ent.get("nodeids", {}).items():
                index[nid] = {
                    "file": filename,
                    "category": cat,
                    "issue": meta.get("issue", "") if isinstance(meta, dict) else "",
                }
    if temp_data:
        for g in temp_data.get("groups", []):
            for nid in g.get("nodes", []):
                index[nid] = {
                    "file": FILE_TEMP,
                    "category": g.get("category", ""),
                    "issue": g.get("issue", ""),
                }
    if platform_data:
        for nid in platform_data.get("passed_a3", []):
            index.setdefault(nid, {"file": FILE_PLATFORM, "category": "", "issue": ""})
        for nid in platform_data.get("passed_a5", []):
            index.setdefault(nid, {"file": FILE_PLATFORM, "category": "", "issue": ""})
    if running_skip_data:
        for nid, meta in running_skip_data.items():
            reason = meta.get("reason", "") if isinstance(meta, dict) else ""
            index.setdefault(nid, {"file": FILE_RUNNING_SKIPED,
                                   "category": "", "issue": reason})
    return index


def _load_json_if_exists(path: str):
    return load_json(path) if os.path.exists(path) else None


def build_index(config_dir: str) -> dict:
    """按目录加载 conf 后委托 build_index_from_data（config_dir 现指向运行时拉取的上游 conf）。"""
    return build_index_from_data(
        load_type_a(config_dir),
        _load_json_if_exists(os.path.join(config_dir, FILE_TEMP)),
        _load_json_if_exists(os.path.join(config_dir, FILE_PLATFORM)),
        _load_json_if_exists(os.path.join(config_dir, FILE_RUNNING_SKIPED)),
    )


# ---------------------------------------------------------------------------
# 命中规则（ops / api-ATen / nodeid 路径），与 Go reportgen 的判定顺序一致
# ---------------------------------------------------------------------------
@dataclass
class RuleResult:
    category: str                       # 来自 error_routing.json 的 category
    target_file: Optional[str] = None   # 新建分组要写入的 conf 文件（仅 addable 时有效）
    group_log: Optional[str] = None     # 命中 groups[] 时 = routing log[] 元素；结构型规则 = None
    addable: bool = False               # True=可自动新建分组；False=仅标注
    rule_name: str = ""                 # 命中的规则名（error_routing.json 的 name）
    group: Optional[dict] = None        # temporary 等按分组写入时的目标分组描述
    issue: str = ""                     # 命中的规则 issue（新分组用）
    matched_op: Optional[str] = None    # ops_aclnn 结构型命中时 = 被命中的算子短名（如 "VarMean"）


def load_ops(conf_dir: Optional[str] = None, source: Optional[str] = None) -> List[str]:
    """读取 disabled_ops.json（字符串数组）。"""
    data = load_json(os.path.join(conf_dir or REPO_CONF_DIR, source or FILE_OPS))
    return [str(x).strip() for x in data if str(x).strip()]


def load_api_aten_names(conf_dir: Optional[str] = None,
                        source: Optional[str] = None) -> List[str]:
    """读取 disabled_api_aten.json，展开为匹配名列表（aten 加 aten:: 前缀）。"""
    data = load_json(os.path.join(conf_dir or REPO_CONF_DIR, source or FILE_API_ATEN))
    names = [str(x).strip() for x in data.get("api", []) if str(x).strip()]
    names += ["aten::" + str(x).strip() for x in data.get("aten", []) if str(x).strip()]
    return names


def _is_ident_char(ch: str) -> bool:
    return ch == "_" or ("0" <= ch <= "9") or ("a" <= ch <= "z") or ("A" <= ch <= "Z")


def word_boundary_contains(s: str, name: str) -> bool:
    """name 是否以独立标识符形式出现在 s 中（前后均不是字母/数字/下划线）。"""
    if not name:
        return False
    start = 0
    while True:
        idx = s.find(name, start)
        if idx < 0:
            return False
        left_ok = idx == 0 or not _is_ident_char(s[idx - 1])
        end = idx + len(name)
        right_ok = end == len(s) or not _is_ident_char(s[end])
        if left_ok and right_ok:
            return True
        start = idx + 1


def match_api_aten(message: str, names: List[str]) -> str:
    """返回命中的 API/ATen 名（词边界完全匹配，取最长）。"""
    best = ""
    for name in names:
        if len(name) > len(best) and word_boundary_contains(message, name):
            best = name
    return best


def match_ops(message: str, ops: List[str]) -> str:
    """返回真实调用失败的算子名：仅认 `call <op> failed` 形式，取最长。"""
    best = ""
    for op in ops:
        if len(op) > len(best) and ("call " + op + " failed") in message:
            best = op
    return best


def match_path_rule(nodeid: str) -> Optional[RuleResult]:
    """仅匹配 skip_rules 的 nodeid 路径规则；命中返回 addable=False（仅标注）。"""
    for rule in load_routing().get("skip_rules", []):
        if rule.get("type") != "nodeid_path":
            continue
        for fragment in rule.get("fragments", []):
            if fragment in nodeid:
                return RuleResult(rule.get("category", ""), None, None, False,
                                  rule.get("name", ""))
    return None


# 日志中的 aclnn 接口名：优先取 `call aclnnXxx failed`，否则退回 `call aclnnXxx`
RE_ACLNN_FAILED = re.compile(r"call\s+(aclnn[A-Za-z0-9_]+)\s+failed")
RE_ACLNN_CALL = re.compile(r"call\s+(aclnn[A-Za-z0-9_]+)")


def extract_cann_apis(message: str) -> List[str]:
    """从日志中提取 aclnn 接口名（去重保序），用于填写 nodeids[*].cann。"""
    if not message:
        return []
    found: List[str] = []

    def _add(name: str) -> None:
        if name not in found:
            found.append(name)

    for mo in RE_ACLNN_FAILED.finditer(message):
        _add(mo.group(1))
    if not found:
        for mo in RE_ACLNN_CALL.finditer(message):
            _add(mo.group(1))
    return found


def compose_cann(logs_by_platform: dict) -> str:
    """拼装上游 cann 字段：`A3侧接口|A5侧接口`，多接口用 `; ` 分隔。

    与上游取值一致：某平台无接口时该侧留空（如 `aclnnConvolution|`），
    两侧都取不到则返回空串。
    """
    parts = ["; ".join(extract_cann_apis(logs_by_platform.get(p, "")))
             for p in ("a3", "a5")]
    if not parts[0] and not parts[1]:
        return ""
    return "|".join(parts)


# ---------------------------------------------------------------------------
# 删减线日志校验（有界片段 + 三档）
#
# blacklist-report.json 的 a3_log/a5_log 可达数百 MB，不能整段带进 parsed_cases；
# 只保留有界片段（首尾），用于和上游 conf 的分组 log 比对：
#   same      —— 本次失败仍命中该 nodeid 所属分组的 log（同一问题，保持黑名单）
#   different —— 本次失败不再命中原分组（原问题疑似消失，分组失效，交人工复核）
#   unknown   —— 无日志 / 该 nodeid 在 conf 中没有可比的 log（temporary 等）
# ---------------------------------------------------------------------------
PATROL_LOG_SNIPPET = 2000
LOG_SAME = "same"
LOG_DIFFERENT = "different"
LOG_UNKNOWN = "unknown"


def bounded_snippet(message: str, limit: int = PATROL_LOG_SNIPPET) -> str:
    """把日志裁剪为有界片段：超长时保留头 3/4 + 尾 1/4，避免丢掉末尾的错误码。"""
    if not message:
        return ""
    if len(message) <= limit:
        return message
    head = limit * 3 // 4
    tail = limit - head
    return message[:head] + "\n...[truncated]...\n" + message[-tail:]


def expected_logs_by_nodeid(type_a_entries) -> dict:
    """nodeid -> 所在分组的 log 元素列表（仅类型 A：dtype/hardware）。"""
    out: dict = {}
    for _filename, entries in type_a_entries or []:
        for ent in entries:
            logs = [x for x in normalize_logs(ent.get("log")) if x.strip()]
            for nid in ent.get("nodeids", {}):
                out.setdefault(nid, []).extend(logs)
    return out


def compare_failure_log(message: str, expected_logs: Optional[List[str]]) -> str:
    """三档比对本次失败日志与 nodeid 所属分组的 log。"""
    if not message or not expected_logs:
        return LOG_UNKNOWN
    msg = message.strip()
    for item in expected_logs:
        if item.strip() == msg:
            return LOG_SAME
    for item in expected_logs:
        if _element_in_message(item, msg):
            return LOG_SAME
    return LOG_DIFFERENT


def classify_by_rules(nodeid: str, message: str, ops: Optional[List[str]] = None,
                      api_names: Optional[List[str]] = None) -> Optional[RuleResult]:
    """按 error_routing.json 做主判定：命中即返回 RuleResult，全没命中返回 None。

    匹配源（routing 自包含，不依赖上游 conf 运行时拉取）::

      1. routing files[].groups[] — 上游 conf dtype/hardware entry 的完整镜像
         （131 条 groups，log[] 原样搬，xxx → {dtype} 占位符，含 | 同时出现语义）

      2. routing files[].rules[] — 结构型规则（ops_aclnn / api_aten_temporary）
         从 disabled_ops.json / disabled_api_aten.json 读名单，匹配算子名 / API 名

    核心约束：
      • 只有 routing 里已有的 groups[] 才是合法分类依据
      • 不造新 entry，仅限 routing 和 disabled 名单归类
      • files key 顺序 = 优先级（hardware → dtype → temporary → platform_passed_diff）
      • 同一 file 内 groups[] 先于 rules[]（log 匹配比结构型更精确）
    """
    message = message or ""
    routing = load_routing()

    for filename, target in routing.get("files", {}).items():
        if target.get("addable", True) is False:
            continue
        default_category = target.get("category", "")

        # ── groups[]：上游 conf 镜像 + 手写 sparse ──────────────────────
        matched = _match_groups(target.get("groups", []) or [], message,
                                ops, api_names)
        if matched is not None:
            group_name, issue, cond = matched
            # cond 就是 routing 的 log[] 元素（= 上游 conf 真实 log 元素）
            return RuleResult(default_category, filename, cond, True,
                              group_name, None, issue)

        # ── rules[]：结构型（ops / api_aten） ──────────────────────────
        for rule in target.get("rules", []):
            typ = rule.get("type")
            if typ in ("ops", "api_aten"):
                matched = _match_rule(rule, message, ops, api_names)
                if not matched and typ == "ops":
                    # disabled_ops.json exact match 未命中 → fallback：
                    # 从日志 exact 提取 call aclnnXxx failed 里的算子名（不能 substring）
                    mo = RE_ACLNN_FAILED.search(message)
                    if mo:
                        matched = mo.group(1)  # 完整算子名，如 "aclnnVarMean"
                if matched:
                    issue = rule.get("issue", "") or \
                            (rule.get("group") or {}).get("issue", "")
                    if typ == "ops":
                        # ops_aclnn 统一 category，不细分算子名
                        return RuleResult("aclnnxx not supported", filename, None, True,
                                          rule.get("name", ""), None, issue,
                                          matched_op=matched)
                    return RuleResult(rule.get("category") or default_category,
                                      filename, None, True,
                                      rule.get("name", ""), rule.get("group"),
                                      issue)

    return None


def _match_groups(groups: list, message: str, ops, api_names):
    """遍历 groups[]，返回第一条命中的 (group_name, issue, matched_cond) 或 None。"""
    for g in groups:
        name = g.get("name", "")
        issue = g.get("issue", "")
        for cond in g.get("log", []) or []:
            if _match_log_cond(cond, message, ops, api_names):
                return (name, issue, cond)
    return None


def _match_log_cond(cond, message, ops, api_names) -> bool:
    """一条 group.log 条件是否命中日志。

    条件只能是 str（上游 conf 的 log 元素，含占位符 `{xxx}`）：
      - 无占位符：
        * 无 `|` → 子串包含（_element_in_message 单片段）
        * 含 `|` → 按 `|` 拆多段，全部同时出现才算命中（上游原生语义）
      - 含 `{xxx}` 占位符（上游维护者用 xxxx 作通配，routing 统一转成 {xxx}）：
        * `{dtype}` / `{op}` / `{var}` → 任意正则转 `.*`
        * 含 `|` 先按 `|` split，每段单独转 regex，全部命中才算 True
    """
    if not isinstance(cond, str):
        return False
    has_placeholder = bool(re.search(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", cond))
    if not has_placeholder:
        return _element_in_message(cond, message)
    # 含占位符：转 regex 匹配
    segments = cond.split("|")
    for seg in segments:
        pattern = re.sub(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", r".*", seg.strip())
        if not re.search(pattern, message):
            return False
    return True


def _match_rule(rule: dict, message: str, ops: Optional[List[str]],
                api_names: Optional[List[str]]) -> Optional[str]:
    """旧 schema rules[] 的匹配（供 ops / api_aten / regex / keywords 兼容）。"""
    typ = rule.get("type")
    if typ == "keywords":
        for kw in rule.get("keywords", []):
            if kw in message:
                return kw
    elif typ == "regex":
        for pattern in rule.get("regex", []):
            mo = re.search(pattern, message)
            if mo:
                return mo.group(0)
    elif typ == "api_aten":
        names = api_names if api_names is not None else load_api_aten_names(
            source=rule.get("source"))
        return match_api_aten(message, names)
    elif typ == "ops":
        op_list = ops if ops is not None else load_ops(source=rule.get("source"))
        return match_ops(message, op_list)
    return None


def group_issue(type_a_entries, filename: str, group_log: str) -> str:
    """取上游某日志分组内 nodeid 的多数 issue，作为并入该组新节点的 issue。

    上游 issue 是按算子/根因逐节点维护的，同一分组内可能不同；取多数值
    是该组当前追踪的主 issue，比 category 默认值更贴近上游实际。
    """
    for fname, entries in type_a_entries or []:
        if fname != filename:
            continue
        for ent in entries:
            if group_log in normalize_logs(ent.get("log")):
                counts = Counter(
                    (v.get("issue") or "").strip()
                    for v in (ent.get("nodeids") or {}).values()
                    if isinstance(v, dict) and (v.get("issue") or "").strip()
                )
                return counts.most_common(1)[0][0] if counts else ""
    return ""


# ---------------------------------------------------------------------------
# 日志匹配（§4.2 / §5）三档
# ---------------------------------------------------------------------------
@dataclass
class ClassifyResult:
    category: str
    hit: bool                       # True=命中已有日志分组（可归组），False=新类待人工确认
    source_file: Optional[str] = None   # 命中所在文件名
    group_log: Optional[str] = None     # 命中的 log 元素（补丁据此定位分组）


def _log_fragments(element: str) -> List[str]:
    """log 元素按 `|` 拆片段；全部片段都出现才算同一错误。"""
    return [f.strip() for f in element.split("|") if f.strip()]


def _element_in_message(element: str, message: str) -> bool:
    frags = _log_fragments(element)
    return bool(frags) and all(f in message for f in frags)


def classify_log(log: str, type_a_entries: List[Tuple[str, List[dict]]]) -> ClassifyResult:
    """单档匹配：上游 conf TYPE_A 的某条 log 元素是否是这条失败日志的子串。

    上游 conf 的 log[] 每个元素是一条从真实失败日志中提取的片段；
    含 `|` 的元素表示多条子片段**必须同时出现**才算匹配。

    多条上游 entry 同时命中时，取 log 元素最长的那条（避免短片段 `DT_UINT16`
    抢占更具体的 `"not implemented for DT_UINT16"` 分组）。
    """
    log = (log or "").strip()
    if not log:
        return ClassifyResult("", False)
    best: Optional[Tuple[int, str, str, str]] = None
    for filename, entries in type_a_entries:
        for ent in entries:
            for item in normalize_logs(ent.get("log")):
                if _element_in_message(item, log):
                    cand = (len(item), filename, ent.get("category", ""), item)
                    if best is None or cand[0] > best[0]:
                        best = cand
    if best is not None:
        return ClassifyResult(best[2], True, best[1], best[3])
    return ClassifyResult("", False)


# ---------------------------------------------------------------------------
# 连续计数（记录来自「最近 RECENT_RUNS 次上游 run」窗口，非本地历史）
# 序列分组由 judge._series_map 一次完成，此处只做尾部连续统计。
# ---------------------------------------------------------------------------
def consecutive_tail(series: List[str], target: str, max_n: Optional[int] = None):
    """从序列末尾向前统计连续 == target 的次数，返回 (count, saw_failed)。

    - target 一般传 "passed"（删减）或 "failed"（加入）。
    - 遇到 failed/errors/error 视为 saw_failed=True 并停止；其余（skipped 等）纯中断。
    """
    count = 0
    saw_failed = False
    for st in reversed(series):
        if st == target:
            count += 1
        elif st in FAILED_STATUSES:
            saw_failed = True
            break
        else:
            break
        if max_n is not None and count >= max_n:
            break
    return count, saw_failed


def is_failed(status: str) -> bool:
    return status in FAILED_STATUSES


def is_skipped(status: str) -> bool:
    return status in SKIPPED_STATUSES