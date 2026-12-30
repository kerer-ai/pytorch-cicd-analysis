# 查看测试源码推导 API 参考

本文件是 `failed-case-api-extractor` 阶段 3 的方法细节：**凡初筛未确定/存疑的用例，必须获取对应 commit 的测试源码，读实际代码确认其测试的 API**，不能只靠用例名推导。

## 获取测试源码

**必须基于失败流水线的 commit（`head_sha`），不能使用本地代码或 main 分支代码。**

```bash
# head_sha 已在阶段 1 获取
curl -s "https://raw.githubusercontent.com/Ascend/pytorch/<HEAD_SHA>/test/<test_file>.py" -o <cache_dir>/<test_file>.py
```

Ascend/pytorch nightly 直接使用上游 pytorch 测试代码，`test/nn/`、`test/distributions/` 等文件都在该 commit 的 `test/` 目录下。

效率要求：

- **按测试文件分组拉取**：把"未确定清单"按 `file` 分组，一个文件一次请求，组内用例共享同一份源码
- 只拉未确定用例涉及的文件，不要全量克隆仓库
- 拉取的源码缓存到 `$RUNNER_TEMP` 或输出目录，避免重复请求

## 用例类型与定位方法

### 1. OpInfo 用例（test_ops.py、*_opinfo.py、functorch/test_ops.py 等）

用例名嵌入 op 名，但校验失败或名字歧义时，回源码确认：

- 在测试文件中找到生成该用例的 `op_db` 引用，op 名对应 `torch/testing/_internal/common_methods_invocations.py` 中的 `OpInfo` 条目（`name=` 或 `variants=`）
- 例：`test_compare_cpu_index_add_npu_float32` → op_db 中 `index_add` → api = `index_add`
- 前缀/后缀剥取见 [extraction_rules.md](extraction_rules.md)；源码确认用于处理剥取歧义（参数尾巴、多段下划线）

### 2. 普通测试方法（test/nn/、test/distributions/ 等）

读测试方法体，找**被 assert 包围的实际调用行**：

```python
def test_Conv2d_size_1_kernel(self):
    ...
    out = F.conv2d(input, weight)   # ← 这才是被测 API
    self.assertEqual(out, expected)
```

- 方法名与调用不一致时**以源码为准**：`test_Conv2d_size_1_kernel` → `torch.nn.functional.conv2d`，不要从方法名硬猜
- `self.<method>(...)` 封装调用时，追到被调方法体找真实 API
- 模块测试（`nn.Conv2d(...)` 实例化后调用）→ `torch.nn.Conv2d`
- 参数化/装饰器展开的用例（`@parametrize`、`instantiate_device_type_tests`），确认参数只改输入不改 API 本体

### 3. 分布式用例（test/distributed/）

多为流程性测试，无单一被测 API：留空（不写键）。若能明确识别（如单测 `dist.all_reduce` 封装），按实际调用给 `torch.distributed.xxx`。

### 4. 超时/crash 用例

无 traceback、message 无 API 线索时：源码看一眼是否有单一主导 API；没有则留空，如实记录到报告。**宁可留空也不要编造。**

## 冲突裁决

同一用例多个来源给出不同值时，优先级：

```
源码确认 > OpInfo 反推（名单校验通过）> 日志名单匹配 > traceback 帧
```

来源 B/C 命中的 API 若在源码中找不到任何对应调用，降级为存疑并人工复核。
