---
name: failed-case-api-extractor
description: "为 Ascend/pytorch nightly 测试产物中的全部失败用例批量推断对应 API，产出 nodeid->api 映射 case_api.json。触发场景：Nightly Decoupling Report 流水线生成 failed_testcases.xlsx 的 api 列、批量标注失败用例对应 API、算子支持度统计前置。触发词：失败用例 API 提取、api 字段、case_api.json、用例对应 API、api 列。"
---

# Failed Case API Extractor

为 Ascend/pytorch nightly 运行的所有失败用例推断其对应 API，产出 `case_api.json`（nodeid -> api 映射）。reportgen 以 `-api-map` 消费该文件，填充 `failed_testcases.xlsx` 末列 `api`。

## 适用场景

- Nightly Decoupling Report 流水线为 `failed_testcases.xlsx` 生成 api 列
- 用户需要批量获得失败用例与 API 的映射关系
- 用户需要按 API 维度统计失败用例（算子支持度分析前置）

## 提取工作流

按以下 5 个阶段依次执行。每个阶段的输出是下一阶段的输入。

### 阶段 1：产物盘点与运行信息

确认输入产物结构，统计失败用例规模，并获取运行 commit（后续拉取测试源码必须基于它）。

```bash
# 扫描产物目录，统计失败用例
python3 -c "
import json, glob
total = 0
for f in glob.glob('<产物目录>/**/*.jsonl', recursive=True):
    for line in open(f, encoding='utf-8'):
        line = line.strip()
        if not line:
            continue
        try:
            c = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(c, dict) and c.get('status') in ('failed', 'error') and c.get('nodeid'):
            total += 1
print('failed/error cases:', total)
"

# 获取失败流水线的 commit（拉取测试源码的依据）
curl -s "https://api.github.com/repos/Ascend/pytorch/actions/runs/<RUN_ID>" | python3 -c "
import json, sys; d = json.load(sys.stdin)
print('head_sha:', d['head_sha'])
print('workflow:', d['name'])
"
```

记录关键字段：`head_sha`。**阶段 3 拉取测试源码必须基于该 commit，不能使用 main 分支代码。**

### 阶段 2：脚本化批量初筛（三层规则）

写 Python 脚本对全部失败用例跑三层规则初筛，产出初版映射和"未确定清单"。详细规则见 [references/extraction_rules.md](references/extraction_rules.md)。

1. **来源 A — nodeid OpInfo 反推**：形态 `test_{场景}_{op}_{设备}_{dtype}`，剥场景前缀与设备+dtype 后缀取 op 名，用 op 名单做最长前缀匹配校验
2. **来源 B — 报错日志名单匹配**：词边界匹配 `conf/disabled_api_aten.json` 的 api 名单；`call\s+(\w+)\s+failed` 命中 `conf/disabled_ops.json` 取 aclnn 算子名
3. **来源 C — traceback 最深 torch 帧**：定位 message 中最后一个 `File ".../torch/..."` 帧，取代码行中的调用 API

用例量为万级，**禁止逐条读入上下文分析**，必须全程用脚本批量处理；模型只负责规则设计、结果抽检与规则修正。

初筛后按置信度分桶：

- **确定**：来源 A 通过 op 名单校验，或来源 B 命中名单 → 直接进入初版映射
- **未确定/存疑**：仅来源 C 命中且 traceback 不含明确调用、候选 op 校验失败、无任何命中 → 进"未确定清单"，交阶段 3

### 阶段 3：查看测试源码推导未确定用例（关键）

**不能仅依靠用例名猜测 API。** 凡初筛未确定或存疑的用例，必须获取对应 commit 的测试源码，读测试方法实际代码来确认其测试的 API。

```bash
# 获取测试文件源码（必须基于运行 commit，不能用本地代码或 main 分支）
curl -s "https://raw.githubusercontent.com/Ascend/pytorch/<HEAD_SHA>/test/<test_file>.py"

# 上游 pytorch 的测试文件（test/nn/、test/distributions/ 等）同样在该 commit 的 test/ 目录下
# Ascend/pytorch nightly 直接使用上游测试代码
```

阅读测试代码时重点关注：

- 测试方法体中实际调用的 torch API（被 assert 包围的调用行），方法名与调用不一致时**以源码为准**（如 `test_Conv2d_size_1_kernel` 实际调 `F.conv2d`）
- OpInfo 用例对应的 `op_db` 条目（`op=` 参数、`OpInfo` 的 `name`/`variants`）
- `self.<method>` 封装调用时追到被调方法的真实 API
- 参数化/装饰器展开的用例，确认参数不影响 API 本体

效率要求：按测试文件分组拉取（一个文件一次请求，同文件用例共享），不要每个用例单独请求；只拉"未确定清单"涉及的文件。详细方法见 [references/test_source_lookup.md](references/test_source_lookup.md)。

### 阶段 4：抽样校验与规则修正

- 每个来源（A/B/C/源码确认）随机抽 ≥20 条，核对提取值与用例实际 API 是否一致
- 发现系统性错误必须修正规则、重跑全量并复验，直至各来源抽样准确率 ≥95%
- 校验结论写入 `api_extract_report.md`

### 阶段 5：产出

写 `case_api.json` 并用 `python3 -m json.tool` 校验合法性；写 `api_extract_report.md` 报告统计：失败用例总数、各来源命中数、源码确认数、未命中数。超时类（无 traceback）用例允许大量未命中，如实记录即可。

## API 命名规范

| 来源 | 格式 | 示例 |
|---|---|---|
| OpInfo op 名 | op 原名 | `index_add` |
| torch 函数 | 全路径 | `torch.linalg.lu_factor` |
| Tensor 方法 | `torch.Tensor.xxx` | `torch.Tensor.item` |
| nn.functional | 别名展开为全路径 | `torch.nn.functional.conv2d` |
| nn 模块 | `torch.nn.Xxx` | `torch.nn.Conv2d` |
| aclnn 算子 | aclnn 原名 | `aclnnAdd` |

每个用例只写一个最具体的值；不带参数、异常信息、空格；长度 ≤ 80。

## 产出格式

- `case_api.json`（必须）：JSON 对象 `{"<nodeid>": "<api>", ...}`，UTF-8。键必须与产物中的 nodeid **完全一致**（reportgen 按 nodeid 精确匹配）；无法确定的用例**不写键**（reportgen 对应单元格留空）
- `api_extract_report.md`（必须）：提取方法、各来源命中计数、抽样校验结论

## 注意事项

1. **必须基于对应 commit 获取测试代码**：不能使用本地代码或 main 分支代码，因为代码可能已变化
2. **多来源冲突时以源码为准**：优先级 = 源码确认 > OpInfo 反推 > 日志名单匹配 > traceback 帧
3. **不确定宁可留空**：宁可不写键也不要编造 API
4. **nodeid 精确匹配**：`case_api.json` 的键与产物 nodeid 完全一致，含 `::` 分隔与参数化后缀
5. **超时类用例允许未命中**：无 traceback、源码也无单一 API 的用例，如实留空
6. **不修改分析仓**：`conf/` 仅读取；中间产物放调用方指定输出目录或 `$RUNNER_TEMP`
