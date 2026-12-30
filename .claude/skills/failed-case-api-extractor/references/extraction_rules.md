# 三层初筛规则详解

本文件是 `failed-case-api-extractor` 阶段 2 的规则细节。三层规则按优先级依次尝试，单个用例取首个命中来源。

## 产物 jsonl 结构

`npu-full-test-summary` 解压目录包含 `*_cases_results_by_file.jsonl`、`shard_*_cases.jsonl` 等，每行一个 JSON 对象：

```json
{"nodeid": "test/test_ops.py::TestCommonNPU::test_compare_cpu_index_add_npu_float32", "status": "failed", "message": "AssertionError: Tensor-likes are not close!...", "file": "test/test_ops.py", "case_idx": 447}
```

失败用例 = `status ∈ {failed, error}`，按 nodeid 去重（同一 nodeid 可能在多个 jsonl 中出现，保留首现）。

## 来源 A：nodeid OpInfo 反推

OpInfo 框架生成的用例名形如 `test_{场景}_{op}_{设备}_{dtype}`，op 名嵌在中间。

### 剥前缀

先剥 `test_`，再剥已知场景前缀（以实际数据归纳为准，常见）：

| 文件 | 常见场景前缀 |
|---|---|
| test_ops.py | `test_compare_cpu_`、`test_fake_`、`test_fake_autocast_`、`test_numpy_`、`test_python_ref_`、`test_python_ref_executor_`、`test_out_`、`test_out_warning_`、`test_dtypes_`、`test_variant_consistency_`、`test_noncontiguous_samples_` |
| test_ops_gradients.py | `test_grad_`、`test_fn_grad_`、`test_fn_gradgrad_`、`test_fn_fwgrad_bwgrad_`、`test_forward_mode_AD_`、`test_inplace_grad_` |
| functorch/test_ops.py | `test_grad_`、`test_jvp_`、`test_vjp_`、`test_vmap_`、`test_grad_and_vmap_`、`test_vmapvjp_` |
| test_meta.py | `test_meta_`、`test_dispatch_meta_`、`test_dispatch_symbolic_meta_` |
| test_torchinductor_opinfo.py | `test_comprehensive_`、（部分直接 `test_{op}_{参数}_{设备}_{dtype}`） |

### 剥后缀

尾部 `_{设备}_{dtype}`：

- 设备：`cpu`、`cuda`、`npu`、`meta`、`xla`、`privateuse1` 等
- dtype：`float32`、`float64`、`float16`、`bfloat16`、`complex32`、`complex64`、`complex128`、`uint8`-`uint64`、`int8`-`int64`、`bool` 等

### 候选校验（最长前缀匹配）

剩余中间部分为候选 op 名。候选可能粘着参数尾巴（如 `nextafter_noncontiguous_False` 真实 op 为 `nextafter`，`adaptive_max_pool2d1` 真实 op 为 `adaptive_max_pool2d`）——必须用 op 名单做**最长前缀匹配**校验，不能只靠字符串切分。

op 名单获取（任选其一）：

```bash
# 方式 1：从运行 commit 的 op_db 归纳（权威）
curl -s "https://raw.githubusercontent.com/Ascend/pytorch/<HEAD_SHA>/torch/testing/_internal/common_methods_invocations.py" -o cmiv.py
# 解析其中 OpInfo( 的 name= / 首个字符串参数、DtypeInfo 条目等

# 方式 2：从当次 nodeid 全集交叉归纳（候选词在多个场景/设备/dtype 下重复出现的作为 op）
```

校验不通过的候选丢弃，交给后续来源。**非 OpInfo 文件（如 test/nn/、test/distributions/）不要用来源 A 硬套**，直接交后续来源或阶段 3。

## 来源 B：报错日志名单匹配

复用分析仓 `conf/` 名单，与分析仓 `checkAPIATenInMessage` / `checkOpsInMessage` 同规则：

1. **api 名单**：`conf/disabled_api_aten.json` 的 `api` 数组（如 `Tensor.cauchy_`、`torch.linalg.lu_factor`），对 message 做**词边界匹配** → 取命中的 API 名
2. **算子名单**：`conf/disabled_ops.json` 的 aclnn 算子数组，`call\s+(\w+)\s+failed` 提取的算子名命中名单 → 取 aclnn 算子名（如 `aclnnAdd`）

## 来源 C：traceback 最深 torch 帧

在 message 的 traceback 中定位**最后一个** `File ".../torch/..."` 帧，取其代码行中的调用 API：

- `torch.xxx(...)` → `torch.xxx`
- `F.xxx(...)`（`torch.nn.functional` 别名）→ 展开为 `torch.nn.functional.xxx`
- `Tensor.xxx` / `self.xxx`（Tensor 方法）→ `torch.Tensor.xxx`
- `torch/nn/modules/xxx.py` 的 forward 帧 → 模块名（如 `Conv2d` → `torch.nn.Conv2d`）

跳过 `torch/testing/`、`torch/autograd/`、`torch/overrides.py` 等框架内部帧——它们不是被测 API。traceback 不含明确调用行（如超时、crash 无 Python 栈）时来源 C 未命中。

## 结果分桶

| 桶 | 条件 | 去向 |
|---|---|---|
| 确定 | 来源 A 通过名单校验；来源 B 命中 | 初版映射 |
| 存疑 | 仅来源 C 弱命中（无明确调用行） | 阶段 3 |
| 未确定 | 候选校验失败、无任何命中 | 阶段 3 |
