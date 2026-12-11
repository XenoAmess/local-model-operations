# CUDA 整数位集筛选接口草案

服务已上线。当前字段和服务端验收见[统一模型服务](unified-model-service.md#cuda-位集筛选)，另有[首个研究批次回执](../../../docs/evidence/2026-12-12-cuda-bitset-first-research-batch.json)。

## 暴露范围

在现有 `POST /v1/compute/jobs` 增加注册程序 `bitset_filter_v1`。客户端提交参数，服务端在 NVIDIA GPU 上执行无符号整数位运算。作业查询和结果下载沿用 `GET /v1/compute/jobs/{id}` 和 `GET /v1/compute/jobs/{id}/result`。沿用现有的排队、取消、`Idempotency-Key` 和计量规则。

## 请求

```json
{
  "program": "bitset_filter_v1",
  "width": 13,
  "a": [3, 5, 8],
  "b": [7, 1, 8],
  "require_subset": true,
  "min_intersection_popcount": 1,
  "max_intersection_popcount": 2
}
```

| 字段 | 要求 |
| --- | --- |
| `width` | 整数，取值 1 至 32。每个掩码均为区间 `[0, 2^width)` 内的整数。 |
| `a`、`b` | 两个等长数组。首版每批 1 至 65,536 对掩码。 |
| `require_subset` | 布尔值，默认 `false`。为 `true` 时要求 `(a[i] & b[i]) == a[i]`。 |
| `min_intersection_popcount`、`max_intersection_popcount` | 闭区间上下界，默认 `0` 和 `width`。要求 `0 ≤ min ≤ max ≤ width`。 |

每行计算 `popcount(a[i] & b[i])`，保留满足位数区间以及请求指定子集条件的行。服务端在排队前校验输入，所有位操作采用精确的无符号整数语义。JSON 整数可精确表示全部 32 位掩码。

## 结果

提交成功返回现有的 HTTP 202、作业 ID 和结果地址。完成后，结果体至少包含以下字段，示例对应上面的三行输入。

```json
{
  "program": "bitset_filter_v1",
  "input_count": 3,
  "accepted_indices": [0, 2]
}
```

`accepted_indices` 是原始输入中通过的行号，从 0 开始，严格递增。相同参数在任何受支持的 GPU 上返回相同的行号。计量沿用状态回执的 `result.metering`。首版以批量提交至现有调度器为目标。

## 实现与验收

Python API 可以负责校验、调度和调用 GPU。首版可用 PyTorch 的 CUDA 整数张量实现，用实测吞吐决定是否引入专用 CUDA C++ 内核。版本号固定公开字段和位运算语义。用 Python 的整数位运算建立独立参照，逐项比较边界掩码、空命中和满批结果，再对真实批量测量端到端耗时。科研流程用返回的行号筛选待核对象，随后由证书检查器与 Lean 核验需要形式证明的结论。
