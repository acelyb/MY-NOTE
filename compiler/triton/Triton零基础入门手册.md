# Triton 入门：从十个数相加到 GPU 指令

本文面向第一次接触 GPU 编程的读者，示例使用 Linux。本地源码是 `~/Documents/code/triton`，对应提交 `d3281cd63c`。第一次读可以先完成第 1～3 节，再带着“这一行变成了什么”去看编译器。若从 PyTorch 程序出发，可先读第 7 节的融合实验，再回到第 5.1 节跟踪 Triton 源码。

## 1. 一次加法由谁完成？

假设有两个长度为 10 的数组，要逐项计算 `z[i] = x[i] + y[i]`。用 PyTorch 写 `z = x + y` 就能得到结果。自己用 Triton 写这道题，是为了看清 **GPU 怎样分工、到哪里取数、哪些位置可以写回**。

```mermaid
flowchart LR
  host["CPU 上的 Python：准备 x、y、z，计算 grid"] --> launch["启动一次核函数"]
  launch --> p0["程序实例 0：元素 0～3"]
  launch --> p1["程序实例 1：元素 4～7"]
  launch --> p2["程序实例 2：元素 8、9 有效"]
  p0 --> z["写入 z 的各自区间"]
  p1 --> z
  p2 --> z
```

| 概念 | 在这个例子里是什么意思 |
|---|---|
| 核函数（kernel） | 在 GPU 上对不同数据重复执行的函数。各实例运行同一段代码 |
| 启动网格（grid） | 这次要启动多少个程序实例。一维网格 `(3,)` 的实例编号为 0、1、2 |
| 数据块（tile） | 一个实例负责的一组逻辑元素。这里每块有 4 个位置，最后一块有两个有效位置 |
| 数据布局（layout） | 块内各元素怎样分给线程以及每个线程持有哪些值。块大小 4 表示四个元素，线程分工由后端和编译配置决定 |

不同实例可以按任意顺序运行。这个加法能并行，是因为每个实例只写自己那一段输出，不需要等其他实例给出结果。

## 2. 准备 Linux 环境

本机示例使用 Conda 环境 `quant`（`~/miniconda3/envs/quant`，Python 3.12）。PyTorch `2.8.0+cpu` 和 Triton `3.4.0` 由该环境的 pip 管理，NumPy 复用环境中已有的版本。打开终端后执行：

```bash
conda activate quant
cd ~/Documents/code/MY-NOTE/compiler/triton
python -m pip show torch triton
TRITON_INTERPRET=1 python demos/vector_add.py
```

`pip show` 的 `Location` 应位于 `quant/lib/python3.12/site-packages`。CPU 版支持本手册的解释器、NPU 模拟、CPU 算子融合和离线编译；实际运行 CUDA kernel 需要匹配的 GPU 版 PyTorch 和设备。下面的命令可进一步查看版本、加载位置和 GPU 可用性。

```bash
python -c 'import torch, triton; print(torch.__version__, triton.__version__, triton.__file__); print(torch.cuda.is_available())'
```

PyTorch 在 NVIDIA 和 AMD ROCm 版本中都使用 `torch.cuda` 这一组设备接口。GPU 实验需要与本机驱动匹配的 PyTorch 和 Triton；该提交的 README 列出的硬件范围是 NVIDIA 计算能力 8.0 及以上，或使用 ROCm 6.2 及以上的受支持 AMD GPU。使用发行包可以直接练习。想让修改过的本地编译器参与运行，可在已准备好 PyTorch 的开发环境里按仓库步骤安装：

```bash
cd ~/Documents/code/triton
python -m pip install -r python/requirements.txt
python -m pip install -e .
python -c 'import triton; print(triton.__file__)'
```

最后一条用来确认 Python 加载了哪份 Triton。源码构建默认获取匹配的 LLVM；如果打算复用旁边的 `llvm-project`，先核对 Triton 固定的 LLVM 修订号。只想理解模型，也可以先读下一节的表格和第 5 节的源码测试。[本地安装说明](../../../triton/README.md) · [LLVM 版本配置](../../../triton/cmake/llvm-info.json)

## 3. 第一个核函数：向量加法

下面是[向量加法示例](./demos/vector_add.py)。示例命令在本手册所在目录运行。输入是同长度、连续的一维 `float32` 张量。主机端分配输出，GPU 核函数通过指针写入结果。

```python
import os

import torch
import triton
import triton.language as tl


@triton.jit
def add_kernel(x, y, z, n, BLOCK: tl.constexpr):
    offsets = tl.program_id(0) * BLOCK + tl.arange(0, BLOCK)
    valid = offsets < n
    a = tl.load(x + offsets, mask=valid, other=0.0)
    b = tl.load(y + offsets, mask=valid, other=0.0)
    tl.store(z + offsets, a + b, mask=valid)


if __name__ == "__main__":
    interpreting = os.environ.get("TRITON_INTERPRET") == "1"
    device = "cpu" if interpreting else "cuda"
    n, block = 10, 4
    x = torch.arange(n, dtype=torch.float32, device=device)
    y = torch.ones_like(x)
    z = torch.empty_like(x)

    grid = (triton.cdiv(n, block),)
    compiled = add_kernel[grid](x, y, z, n, BLOCK=block)
    torch.testing.assert_close(z, x + y)
    print(z.tolist())

    if not interpreting:
        print("可查看的编译产物", list(compiled.asm))
```

核函数中有三行值得手算：

1. `tl.program_id(0)` 取当前实例在第 0 维的编号。`tl.arange(0, BLOCK)` 产生块内偏移。形参上的 `tl.constexpr` 表示编译时已知，所以编译器知道这组值的形状。
2. `x + offsets` 表示各个元素的地址；对 `float32` 指针，加 1 就前进一个浮点元素。`tl.load` 在有效位置读取，在被屏蔽的位置使用 `other=0.0`。
3. `tl.store` 的掩码控制哪些结果实际写入。最后一个实例可以对整个逻辑块执行加法，但只允许写下标 8 和 9。

| 实例编号 | `offsets` | `valid` | 写入的输出值 |
|---|---|---|---|
| 0 | 0, 1, 2, 3 | 真、真、真、真 | 1, 2, 3, 4 |
| 1 | 4, 5, 6, 7 | 真、真、真、真 | 5, 6, 7, 8 |
| 2 | 8, 9, 10, 11 | 真、真、假、假 | 9, 10 |

`triton.cdiv(10, 4)` 向上取整得到 3，保证最后两个元素也有人处理。选择适合环境的一条命令：

```bash
# 在支持的 GPU 上编译并运行
python demos/vector_add.py

# 已安装 Triton、PyTorch 和 NumPy 时，也可在 CPU 上解释执行这个例子
TRITON_INTERPRET=1 python demos/vector_add.py
```

两种方式的预期输出都是 `[1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]`。解释器适合单步观察下标和掩码；查看 GPU 指令和测量性能需要走编译执行路径。熟悉这个最小例子后，可以对照官方教程中的 `add_kernel` 和 `add`，看它如何分开核函数与主机端启动代码。[本地向量加法教程](../../../triton/python/tutorials/01-vector-add.py) · [解释器与调试](../../../triton/docs/programming-guide/chapter-3/debugging.rst)

## 4. Triton、MLIR、LLVM 如何接力？

`@triton.jit` 把函数交给 Triton 管理。`add_kernel[grid](...)` 触发运行时查找适用的编译结果。第一次需要某个版本时，Triton 会结合目标 GPU、参数类型、编译期常量等进行专门化编译；后续匹配的调用可以复用缓存。把 `BLOCK` 从 4 改成 128 会改变块的形状，也会产生不同的专门化版本。

```mermaid
flowchart TD
  src["Python 核函数"] --> ttir["TTIR：块内做什么运算"]
  ttir --> ttgir["TTGIR：元素怎样分给 GPU 线程"]
  ttgir --> low["低层 MLIR，包括 LLVM 方言与目标相关操作"]
  low --> llir["LLVM IR，产物名 llir"]
  llir --> ptx["LLVM NVPTX 后端生成 PTX"]
  ptx --> cubin["ptxas 生成 cubin，交给 NVIDIA 驱动"]
  llir --> gcn["LLVM AMDGPU 后端生成 AMDGCN 汇编"]
  gcn --> hsaco["汇编和链接得到 hsaco，交给 AMD 运行时"]
```

**TTIR 和 TTGIR 都采用 MLIR 表示。** MLIR 提供操作、类型、方言和 Pass 框架；Triton 在其上定义了块级读写和 GPU 布局。再往下才是 LLVM IR，以及针对具体 GPU 的代码生成。图里画的是该版本常规 Triton 核函数的两条 GPU 路径。[LLVM 手册中的 MLIR 入门](../llvm/LLVM零基础入门手册.md)

想亲眼看到差别，在上例最后的 `if not interpreting:` 内加上这三行，然后重新运行：

```python
        for stage in ("ttir", "ttgir", "llir", "ptx", "amdgcn"):
            if stage in compiled.asm:
                print(stage, compiled.asm[stage], sep="\n")
```

| 打开哪一层 | 先找什么 | 它回答的问题 |
|---|---|---|
| `ttir` | `tt.load`、浮点加法、`tt.store`，以及读写使用的掩码 | 哪些元素被读取、相加、写回？ |
| `ttgir` | 同一次读取的张量类型上多出的布局，例如 `#ttg.blocked` | 这块数据如何分给线程？ |
| `llir` | LLVM 的函数、指针、算术或目标相关调用 | 高层操作怎样被拆成低层操作？ |
| `ptx` 或 `amdgcn` | 目标汇编中的访存和加法 | 最终采用哪类目标指令？NVIDIA 的 PTX 还要经汇编器生成机器码 |

## 5. 去哪里读源码：跟踪一次读取

以下路径均相对于 `~/Documents/code/triton`。建议先打开后端的 `add_stages` 看完整顺序，再挑一个阶段深入。

| 你想找到什么 | 打开哪个文件 | 看哪个入口 |
|---|---|---|
| 谁在调用时决定编译还是复用缓存？ | [runtime/jit.py](../../../triton/python/triton/runtime/jit.py) | `JITFunction.run` 查缓存并启动核函数 |
| Python 函数怎样变成 TTIR？ | [code_generator.py](../../../triton/python/triton/compiler/code_generator.py) | `ast_to_ttir` 从 Python 抽象语法树生成 IR |
| 谁串起各阶段、保存产物？ | [compiler/compiler.py](../../../triton/python/triton/compiler/compiler.py) | `compile` 组织编译；`CompiledKernel.asm` 按阶段提供产物 |
| 谁有权改变数据布局？ | [NVIDIA 后端](../../../triton/third_party/nvidia/backend/compiler.py) · [AMD 后端](../../../triton/third_party/amd/backend/compiler.py) | `make_ttgir` 组织 GPU 优化，`make_llir` 继续降低，`add_stages` 给出顺序 |
| 指令如何从一种方言变成另一种？ | [TritonToTritonGPU](../../../triton/lib/Conversion/TritonToTritonGPU) · [TritonGPUToLLVM](../../../triton/lib/Conversion/TritonGPUToLLVM) | 找相应操作的转换规则 |

**一个不用 GPU 就能读懂的 Pass 测试。** 打开下面的 `coalesce.mlir`，定位第一个函数 `@transpose`。转置按行读、按列写，两次访存适合的线程分工不同。看文件开头的 `CHECK` 行：测试期望 `tt.load` 使用 `row_layout`，而 `tt.store` 使用 `col_layout`。两者之间的 `ttg.convert_layout` 表达块内元素分工的转换。对照 NVIDIA 后端中的 `passes.ttgpuir.add_coalesce(pm)`，就能把“优化访存”对应到一段实现和一组可检查的输出。[访存合并测试](../../../triton/test/TritonGPU/coalesce.mlir)

若已构建仓库工具并把 `triton-opt` 放入 `PATH`，可单独查看该 Pass 的结果：

```bash
cd ~/Documents/code/triton
triton-opt test/TritonGPU/coalesce.mlir -split-input-file -tritongpu-coalesce | less
```

### 5.1 把示例和源码对起来：一条 `tl.load` 经过谁？

第 3 节里的 Python 文件包含两种代码。主机端的 `torch.arange`、`torch.empty_like` 创建并持有张量，`add_kernel[grid](...)` 确定启动多少个实例。被 `@triton.jit` 装饰的函数体描述每个实例要完成的工作。沿着其中的 `a = tl.load(x + offsets, mask=valid, other=0.0)` 读源码，可以把每个模块和一个具体问题对应起来。

| 模块 | 它接手什么、交出什么 | 在本地代码中找什么 |
|---|---|---|
| JIT 运行时 | 接收 Python 参数、grid 和当前设备，选择已编译的特化版本，或发起编译。准备好之后在当前流上启动 kernel | [jit.py](../../../triton/python/triton/runtime/jit.py) 中 `JITFunction.run` 的缓存查询和 `kernel.run` |
| Python 前端与语言语义 | 前端遍历核函数的 Python 语法树。遇到 `tl.load`，语言层检查指针类型，把掩码和填充值广播到兼容形状，请求构造带掩码的读取操作 | [code_generator.py](../../../triton/python/triton/compiler/code_generator.py) 的 `ast_to_ttir` → [core.py](../../../triton/python/triton/language/core.py) 的 `load` → [semantic.py](../../../triton/python/triton/language/semantic.py) 的 `create_masked_load` 调用 |
| 方言定义 | 规定 `tt.load` 接受哪些操作数、产生什么类型的结果。这样前端、验证器和优化 Pass 能用同一种表示交流 | [TritonOps.td](../../../triton/include/triton/Dialect/Triton/IR/TritonOps.td) 中的 `TT_LoadOp` |
| 管线与 GPU 优化 | 管线选择这个目标要运行的 Pass。具体变换可以改变读取使用的数据布局，使相邻线程更容易合并访存请求 | [compiler.py](../../../triton/python/triton/compiler/compiler.py) 的 `backend.add_stages` → [NVIDIA 管线](../../../triton/third_party/nvidia/backend/compiler.py) 的 `make_ttgir` → [Coalesce.cpp](../../../triton/lib/Dialect/TritonGPU/Transforms/Coalesce.cpp) |
| 降低、代码生成与启动 | 转换规则把块级操作拆成较低层操作，保留掩码语义。目标后端产出设备代码，运行时再把设备指针交给已编译的 kernel | [TritonGPUToLLVM](../../../triton/lib/Conversion/TritonGPUToLLVM) 和目标专用转换；再看第 4 节两条设备路径 |

第 3 节的 `tl.load` 是手写的。若输入是普通 PyTorch 表达式，谁来决定生成包含这条读取的 kernel？第 7 节从它的上游开始。

## 6. 做完向量加法，接下来学什么？

1. **先验证边界。** 保持 `block = 4`，把 `n` 依次改成 1、4、5。运行前先写下需要几个实例、最后一块哪些位置有效，再用 `torch.testing.assert_close` 核对。若只有非整块长度出错，先检查向上取整和两处访存掩码。
2. **再看融合。** 向量加法只做一次运算。Softmax 包含求最大值、减法、指数、求和与除法。读第二个教程时，跟踪一行数据何时从显存读入、哪些中间结果在核函数内消费、何时写回，就能理解融合为何有机会减少访存。[融合 Softmax](../../../triton/python/tutorials/02-fused-softmax.py)
3. **最后读矩阵乘法。** 找出 `tl.dot` 的两个输入块和累加器，再看输出矩阵的一块如何沿公共维度分段累加。到这一步再比较块大小和 `num_warps`。测性能时先验证数值，预热后用 `triton.testing.do_bench` 比较相同输入；GPU 启动是异步的，单纯计时 Python 调用容易只测到提交开销。[矩阵乘法教程](../../../triton/python/tutorials/03-matrix-multiplication.py)

## 7. 普通 PyTorch 函数怎样被优化？

### 7.1 先看优化机会：哪两张临时数组可以省掉？

假设输入是两个同长度、连续的 `float32` 张量，且无需梯度。我们先求和，再把负数截为零（ReLU），最后乘 2。三个操作都是**逐元素**的：计算第 5 个输出只需要第 5 个位置的两个输入。

| 执行方式 | 第 i 个位置经历什么 | 中间结果放在哪里 |
|---|---|---|
| 默认 eager 执行 | PyTorch 依次分派加法、ReLU、乘法，各自调用对应设备的算子实现 | 在常见的独立逐元素实现中，加法写出张量 `s`，ReLU 再读 `s` 并写出张量 `r`，乘法再读 `r` |
| 编译后的一种执行方案 | 一个 kernel 读入 `x[i]`、`y[i]`，在同一次计算中完成加法、ReLU、乘法，写出结果 | 和与 ReLU 的结果可以作为 kernel 内的局部值传递，省去两张临时张量的写回和读回 |

对 N 个元素，按上表逐算子的实现估算，原来要读写 **7N 个元素**（加法 3N、ReLU 2N、乘法 2N）；融合后只需 **3N**（读两个输入、写一个输出）。这是按程序数据流数出的访存量。实际显存流量、kernel 数和耗时还取决于缓存、设备、输入大小和后端选择。默认 eager 下单个算子也可以调用已经高度优化的库。

### 7.2 谁做哪一步？

```mermaid
flowchart TD
  f["Python 函数 f"] --> eager["直接调用：依次分派 PyTorch 算子"]
  f --> dyn["torch.compile：Dynamo 捕获可编译的图片段"]
  dyn --> fx["FX 图：add → relu → mul"]
  fx --> aot["AOTAutograd 相关阶段：整理前向图，训练时处理反向图"]
  aot --> ind["Inductor：降低算子，分析依赖，调度与融合"]
  ind --> gpu["GPU 路径之一：生成 Triton kernel"]
  ind --> lib["选用现成算子或设备库"]
  ind --> cpu["CPU 常见路径：生成 C++ 循环"]
  gpu --> tr["Triton → MLIR 各阶段 → LLVM → GPU 代码"]
```

| 模块 | 对这段程序做什么 | 交给下一层什么 |
|---|---|---|
| TorchDynamo（`torch/_dynamo/`） | 在 Python 执行过程中捕获可追踪的张量运算，记录复用条件（guards），例如张量的类型、设备、形状或步幅约束 | 一段 FX 图和适用条件。遇到无法捕获的 Python 行为时，默认模式可能断图，随后继续捕获 |
| FX（`torch/fx/`） | 用节点和边表示运算及其数据依赖。边告诉我们 ReLU 使用加法的输出 | 可供分析和改写的 `GraphModule`，一次捕获可以包含多个算子 |
| AOTAutograd（`torch/_functorch/`） | 在常用 Inductor 管线中整理图，例如把部分复合算子分解成基础操作。需要求梯度时还会处理前向、反向及反向所需的保存值 | 更便于后端处理的图。本例输入无需梯度，只观察前向 |
| TorchInductor（`torch/_inductor/`） | 把图降低成可调度的计算，分析读写依赖，决定哪些操作融合以及如何生成代码。本例的两个中间值都只在同一条逐元素链上使用 | 调用 kernel 或库的包装代码，以及生成的 kernel。GPU 上常见 Triton 路径，矩阵乘法等也可能调用厂商库 |
| Triton 和 LLVM | 接收 Inductor 生成的 Triton kernel，选择布局、降低操作并产生目标代码 | 可加载的设备程序，随后由运行时启动。其他执行路径复用各自的后端或设备库 |

**把三次张量操作放进同一个 kernel，是 Inductor 在图和调度层做的决定；这个 kernel 里的一块元素怎样分给线程，是 Triton 后端要解决的问题。** PyTorch 与 Triton 位于不同仓库。[PyTorch 编译器总览](https://docs.pytorch.org/docs/stable/torch.compiler.html) · [Inductor 源码](https://github.com/pytorch/pytorch/tree/main/torch/_inductor)

### 7.3 动手：先打印计算图，再看生成代码

下面是[计算图与融合示例](./demos/torch_fusion.py)。需要带 `torch.compile` 的 PyTorch 2.x；Linux CPU 路径还需要可用的 C++ 编译器和 Python 开发头文件。脚本自动选择设备。两次 `torch.compile` 各有用途：第一次用小型自定义后端打印图，第二次才请求 Inductor 生成优化代码。

```python
import torch


def f(x, y):
    s = x + y
    r = torch.relu(s)
    return r * 2.0


def show_fx(gm, example_inputs):
    print(gm.code)
    return gm.forward


if __name__ == "__main__":
    device = "cuda" if torch.cuda.is_available() else "cpu"
    x = torch.arange(-4, 4, dtype=torch.float32, device=device)
    y = torch.ones_like(x)
    expected = f(x, y)

    inspect_graph = torch.compile(f, backend=show_fx, fullgraph=True)
    torch.testing.assert_close(inspect_graph(x, y), expected)

    optimized = torch.compile(f, backend="inductor", fullgraph=True)
    torch.testing.assert_close(optimized(x, y), expected)
    print(device, optimized(x, y).tolist())
```

```bash
TORCH_LOGS="output_code" python demos/torch_fusion.py 2> fusion.log
```

按这个顺序读结果：

1. **终端里的 FX 图。** 在 `gm.code` 中找加法、ReLU、乘法及其依赖。打印图的后端返回 `gm.forward`，可以用来观察 Dynamo 的产物。FX 图中有三个运算节点，最终发射几个 kernel 要到下一层看。
2. **`fusion.log` 里的生成代码。** GPU 上若走 Triton，找 `@triton.jit`、`tl.load`、`tl.store`，顺着中间值看这三次计算是否被放在同一个 kernel 内，再看包装代码调用它几次。CPU 上找生成的 C++ 循环或向量运算；即使成功融合，也会得到不同的目标代码。具体函数名、输出格式和实现由安装版本决定。
3. **数值结果。** 两次 `assert_close` 都与 eager 对照。对这里的输入，期望输出为 `[0, 0, 0, 0, 2, 4, 6, 8]`。`fullgraph=True` 是实验选项：要求捕获一个完整 FX 图，遇到断图就报错；一个完整图仍可能生成多个 kernel。

重复传入满足 guards 的输入时，匹配的编译结果可以复用。要观察重新编译，可用 `TORCH_LOGS="recompiles"` 启动新进程，并在同一脚本中用同一个 `optimized` 函数再处理不同形状的输入；是否触发重新编译取决于 guards 是否仍然成立。用 `TORCH_LOGS="graph_breaks"` 排查普通程序的断图时，可先采用默认的 `fullgraph=False`。[PyTorch 编译器调试与日志](https://docs.pytorch.org/docs/stable/torch.compiler_troubleshooting.html)

### 7.4 一份真实输出：三个图节点，一个 CPU 函数

在 x86-64 Linux、PyTorch `2.8.0+cpu` 上运行上述脚本，两次结果检查都通过。Dynamo 打印的 `forward` 中依次出现 `s = l_x_ + l_y_`、`r = torch.relu(s)`、`mul = r * 2.0`。Inductor 的包装代码只调用一次：

```python
cpp_fused_add_mul_relu_0(arg0_1, arg1_1, buf0)
```

打开该函数，能看到两个输入指针和一个输出指针。以下是生成的 C++ 节选；前两行加载两个输入，中间依次做加法、截零和乘法，最后只有一处输出写回。`tmp5` 是广播到各向量元素的常量 2。

```cpp
auto tmp0 = at::vec::Vectorized<float>::loadu(in_ptr0 + static_cast<int64_t>(x0), static_cast<int64_t>(8));
auto tmp1 = at::vec::Vectorized<float>::loadu(in_ptr1 + static_cast<int64_t>(x0), static_cast<int64_t>(8));
auto tmp2 = tmp0 + tmp1;
auto tmp3 = at::vec::clamp_min(tmp2, decltype(tmp2)(0));
// 省略建立向量常量 tmp5 的两行
auto tmp6 = tmp3 * tmp5;
tmp6.store(out_ptr0 + static_cast<int64_t>(x0));
```

返回值是 `[0.0, 0.0, 0.0, 0.0, 2.0, 4.0, 6.0, 8.0]`。本次实测走 CPU 路径，GPU 生成结果需在对应设备上运行第 7.3 节查看。

如果想读“究竟是谁把三个节点合在一起”，从 PyTorch 2.8 的 `torch/_inductor/compile_fx.py` 进入，跟到 `graph.py` 的 `GraphLowering`，再看 `scheduler.py` 的 `Scheduler.fuse_nodes`。最后一段按目标分开：`codegen/cpp.py` 对应这里看到的 CPU 代码，`codegen/triton.py` 中的 `TritonKernel` 对应可生成 Triton 的 GPU 路径。[调度与融合源码](https://github.com/pytorch/pytorch/blob/v2.8.0/torch/_inductor/scheduler.py) · [GPU 代码生成源码](https://github.com/pytorch/pytorch/blob/v2.8.0/torch/_inductor/codegen/triton.py)

## 8. 怎样让这段 PyTorch 程序跑在自己的芯片上？

如果手头还没有芯片，可以先从第 9 节开始，在 CPU 上跑通一台教学 NPU 的编译器和功能模拟器。

先定一个能验收的目标：在 Linux 主机上创建两个数组，把数据送到设备，运行第 3 节的向量加法，等待设备完成，再把结果读回。这样一次小实验就能检验三件彼此独立的事：**编译器生成了正确的设备程序，运行时按正确的约定启动了它，PyTorch 的张量确实位于预期设备上。** 前两项可以先用 SDK 或模拟器单独验证，最后再接 PyTorch。

### 8.1 先判断哪些部件可以复用

| 你的起点 | 建议的第一步 | 何时涉及 Triton 或 LLVM |
|---|---|---|
| 芯片已有可用的算子库，例如 SDK 已提供向量加法和矩阵乘法 | 用 SDK 跑通一个算子，再把这个调用包装成 PyTorch 算子 | 可以先交付库中已有的算子。需要自动生成新 kernel 或做图融合时，再接编译器 |
| 芯片已有能生成设备代码的 LLVM 后端或厂商编译器 | 弄清编译器接受哪种输入，以及输出如何交给设备运行时 | 写 Triton 的转换，把块、地址和掩码映射到该输入。厂商编译器吃自有 IR 时可以直接接那种 IR |
| 全新指令集，目前只有规格或模拟器 | 定义指令、地址空间、程序入口和参数约定；先让模拟器执行一段手写程序 | 选用 LLVM 生成机器码时才需要做 LLVM Target。若是已有 CPU 架构上新增少量指令，可扩展现有后端 |
| 芯片按 tile 执行，有 DMA 和片上 SRAM，以命令队列驱动 | 先画出一块数据从外存到 SRAM、到计算单元、再回外存的路径 | 可从 TTIR 转到描述 DMA、计算和等待的目标方言。复用 TTGIR 的线程布局前，要确认硬件确实能实现这些语义 |

通用 CPU 上的普通 PyTorch 程序也可以走 Inductor 的 C++ 路径。若目标 CPU 已有 C++ 工具链，先确认 PyTorch、运行库和生成的 C++ 能在该架构构建运行。以下以**由 Linux 主机驱动的计算加速器**为例。[LLVM 后端与自定义指令集](../llvm/LLVM后端与自定义指令集.md)

### 8.2 从芯片规格到一次向量加法

```mermaid
flowchart TD
  spec["约定指针、参数、实例编号和设备程序格式"] --> sdk["SDK 或模拟器运行手写 kernel"]
  spec --> cg["Triton 后端把同一个 kernel 编成设备程序"]
  sdk --> run["用同一个 launcher 运行生成物并读回结果"]
  cg --> run
  run --> eager["PyTorch 设备张量和 eager 算子"]
  eager --> compiledGraph["接入 torch.compile，验证融合与设备分派"]
```

| 模块 | 具体要做的工作 | 第一份可检查的结果 |
|---|---|---|
| **硬件与 kernel ABI** | 约定指针宽度与地址空间、标量类型与对齐、参数顺序、实例编号的来源和程序入口。若有片上存储，还要约定容量和同步语义。ABI 是编译器与启动器共同遵守的二进制接口 | 一页参数表：`x, y, z` 为设备地址，`n` 指定位宽；`BLOCK` 在编译时确定。给定同一组实参，编译器和启动器查到同一字段 |
| **设备 SDK 与运行时** | 提供设备内存分配、主机与设备间拷贝、代码加载、参数打包、提交到队列、等待完成、错误返回和资源释放。已有 Linux 驱动与用户态 SDK 时直接封装其 API | 先用手写设备程序把 42 写入一个输出槽，再跑加法。同步后从设备读回，以此验证加载、指针和启动链路 |
| **Triton 编译后端** | 先支持本例的最小操作集：实例编号、块内序号、整数比较、地址计算、带掩码读写、浮点加法和返回。决定每个逻辑元素对应哪个线程、向量通道或循环迭代 | 保存中间 IR 和设备二进制；把生成物交给刚才验证过的启动器，结果与 CPU 参考实现逐项对照 |
| **PyTorch 设备与算子** | 让框架管理芯片上的张量存储、分配器、设备和流，并支持本例需要的创建、拷贝和运算。为加法注册设备实现，内部可调用算子库或已验证的 kernel | 两个输入和输出都在新设备上；运算后拷回 CPU，比对结果，并通过设备调用记录确认走到了目标实现 |
| **图编译与优化** | 让编译后的图能调用这些设备算子或生成新 kernel。先验证正确性，再决定哪些算子值得融合 | 对第 7 节的 `relu(x + y) * 2` 检查图、生成代码和设备提交记录；若实现了逐元素融合，确认一次提交即可完成三步，并与 eager 对照 |

**拿尾块查一次真实的设计问题。** 仍取 `n=10, BLOCK=4`。编号 2 的实例会计算出地址 8、9、10、11，只有 8、9 允许访问。如果硬件有谓词访存，可以把掩码降低为谓词；若 DMA 只能整块搬运，尾块就需要合法的短传输、标量路径，或由分配器明确保证的填充空间及写回策略。先无条件读取四个元素、再把后两个计算结果丢弃，仍然可能产生越界读。可以用模拟器的地址跟踪检查读写范围，再在输出末尾放置哨兵检查越界写。覆盖长度 1、4、5、10；空张量由主机端直接返回，或遵守 SDK 明确支持的零工作量启动语义。

### 8.3 在本地 Triton 仓库从哪几个接口下手？

以下名称对应本手册使用的提交 `d3281cd63c`。假设为设备临时取名 `mychip`，它只是示例名称。

1. **发现后端。** 默认发现机制读取 Python 包的 `triton.backends` 入口点，并导入相应的 `compiler` 和 `driver` 模块，各查找一个可实例化的后端类。若选择随本仓库构建外部插件，`setup.py` 会从 `TRITON_PLUGIN_DIRS` 指定的目录读取 `backend/name.conf`、`backend/compiler.py` 和 `backend/driver.py`。先验证 Python 能发现 `mychip`，再调试指令生成。[发现机制](../../../triton/python/triton/backends/__init__.py) · [外部插件构建入口](../../../triton/setup.py)
2. **编译侧实现 `BaseBackend`。** 用 `supports_target` 识别设备和架构，`parse_options` 校验支持的精度、块大小等选项，`add_stages` 注册有序转换。还要实现基类的其余抽象方法，并按实际调用方提供 `get_codegen_implementation`、`pack_metadata` 和 `binary_ext` 等。令编译结果携带入口、架构、资源用量等元数据，缓存标识能区分不兼容的芯片或工具链版本。首个实现可以只支持连续一维 `float32`，对未支持的类型明确报错。[编译后端接口](../../../triton/python/triton/backends/compiler.py) · [实际调用方](../../../triton/python/triton/compiler/compiler.py) · [现有后端阶段示例](../../../triton/third_party/amd/backend/compiler.py)
3. **运行侧实现 `DriverBase` 并对接 SDK。** `is_active` 判断设备是否可用，`get_current_target` 返回实际目标。沿 `JITFunction.run` 补齐当前设备和执行流获取，再沿 `CompiledKernel._init_handles` 接上加载器与 launcher，把设备地址、标量参数、grid 和元数据送入 SDK。这个版本的 `GPUDriver` 默认使用 `torch.cuda`；独立设备应映射到自己的设备管理和队列。若硬件没有 warp，要同时审查 `GPUTarget.warp_size`、布局 Pass 和启动时的线程数检查，确保逻辑分工有可执行的实现。[驱动接口](../../../triton/python/triton/backends/driver.py) · [JIT 启动入口](../../../triton/python/triton/runtime/jit.py) · [设备驱动参考](../../../triton/third_party/amd/backend/driver.py)

### 8.4 PyTorch 接入有三个深度

- **只暴露一个已有算子。** 例如注册 `mychip::vector_add`，由其实现调用 SDK。若原型由 CPU 张量进出，包装函数要显式承担分配与往返拷贝，测量时应把传输成本列出来。如果希望该自定义算子参与图捕获，需要提供与真实输出形状、类型、设备相符的 FakeTensor 实现；要支持训练，还需提供正确的梯度规则。[PyTorch 自定义算子](https://pytorch.org/tutorials/advanced/custom_ops_landing_page.html)
- **让普通 eager 代码使用芯片。** 可以从 PyTorch 的 `PrivateUse1` 设备扩展机制入手，实现张量存储、分配、拷贝、设备上下文和所需的 ATen 算子分派。首个验收目标是张量能移入设备、完成 `x + y` 并移回；随后再扩展 ReLU、乘法、视图和训练所需操作。还应覆盖非连续张量，或在尚未支持时明确限制并测试。[PyTorch 新设备接入](https://docs.pytorch.org/tutorials/advanced/privateuseone.html)
- **让普通 `torch.compile` 程序也能受益。** 可以先为 Dynamo 注册一个接收 FX 图并返回可调用对象的自定义后端，把支持的图段交给 SDK。若目标是复用 Inductor 的调度和 Triton 生成，则还要对接设备接口、调度与代码生成、包装代码的分配和启动。在 PyTorch 2.8 源码中可查 `register_interface_for_device`、`register_backend_for_device` 和 `register_device_op_overrides`；这些内部接口随版本变化。注册了设备、某个算子或 Triton 插件，只完成了各自那一层。验收时同时观察输出数值、生成产物和设备执行记录。[自定义图编译后端](https://docs.pytorch.org/docs/stable/torch.compiler_custom_backends.html) · [PyTorch 2.8 的 Inductor 设备注册入口](https://github.com/pytorch/pytorch/blob/v2.8.0/torch/_inductor/codegen/common.py)

## 9. 没有芯片，从零设计一台 NPU 和它的编译器

第 8 节从已有设备出发。这一节反过来：**先选一个 AI 计算，把它编译成你定义的少数几条命令，用 CPU 模拟这些命令，再用结果反推硬件需要什么。** 这样在购买开发板或编写 RTL（寄存器传输级硬件描述）之前，就能验证分块、地址、累加顺序和存储容量。这里先做静态形状的前向推理。

### 9.1 第一台教学 NPU 需要什么？

选定目标函数 `C = relu(A @ B)`。矩阵乘法检验计算单元，ReLU 检验是否能让中间结果留在片上，非整块尺寸检验搬运和边界处理。约定 A 为 M×K、B 为 K×N、C 为 M×N，均为行优先、连续的二维 FP32 数组。

| 模块 | 原型里的约定 | 编译器据此做的决定 |
|---|---|---|
| 矩阵计算单元 | 一条 `MMA` 计算一个 4×4 块乘法并累加：`Acc += A块 @ B块` | 把 M、N、K 都分块。不同 K 块对同一个输出有贡献，要累加到同一个 Acc |
| 片上 SRAM | A、B 和 Acc 各有一个固定槽，每槽 4×4×4 字节，共 **192 字节** | 逐块载入输入，让输出块留在 SRAM 直到这一轮 K 全部算完 |
| DMA 搬运单元 | `LD_A`、`LD_B` 按行步幅读取有效矩形，未覆盖的片上位置补零；`ST_C` 只写有效矩形 | 行数、列数和偏移写入命令。若真实 DMA 只支持连续传输，就要改为逐行搬运、填充布局或增加硬件能力 |
| 累加器与控制 | `CLEAR` 清零，`RELU` 就地截零。命令按顺序完成 | 每个输出块先清零；所有 K 块累加完成后再做 ReLU。若提前对部分和截零，后面的加法可能给出错误结果 |

这里把“一次块乘法”作为硬件提供的操作。它可以由脉动阵列、向量单元或多个周期实现。所选块宽和 FP32 精度只是便于手算的设计参数。

### 9.2 可以运行的最小编译器

```mermaid
flowchart TD
  src["PyTorch 模型：relu(A @ B)"] --> export["torch.export：捕获静态算子图"]
  export --> match["识别 MatMul → ReLU，读取形状"]
  match --> tile["按输出行、输出列、累加维分块"]
  tile --> cmd["生成 LD、MMA、RELU、ST 等 NPU 命令"]
  cmd --> sim["功能模拟器：执行命令，统计搬运字节"]
  src --> ref["普通 PyTorch：整矩阵参考结果"]
  sim --> check["逐元素比对"]
  ref --> check
```

使用带 PyTorch 2.8 的 Linux CPU 环境，在笔记目录执行：

```bash
cd ~/Documents/code/MY-NOTE/compiler/triton
python demos/npu_demo.py
```

脚本分成四部分，适合一边读源码一边跟踪实参。

| 代码入口 | 输入 → 输出 | 读的时候看什么 |
|---|---|---|
| `MatmulRelu.forward` 与 `torch.export.export` | Python 模型和样例张量 → 带形状的 ATen 算子图 | 前端沿用 PyTorch。需要观察图时，在导出后打印 `program.graph` |
| `compile_graph` | 算子图与块大小 → 有序的 `Command` 列表 | 它检查图中的运算和连线，只接受支持的子集。三重循环中的 i、j 选择输出块，p 选择本次的 K 块。在这里改变循环顺序或复用策略 |
| `Region`、`Command` 与 `simulate` | 命令和输入数组 → 输出矩阵与 DMA 字节数 | `Region` 描述外存中一块有效矩形。模拟器只执行收到的命令，用 CPU 张量表示固定 SRAM 槽，一次小矩阵乘法模拟一条 MMA |
| `demo` | 多组静态形状 → 正确性检查和计数 | 对同一对输入，另用 PyTorch 计算整张矩阵作参考。示例选取能用 FP32 精确表示的小整数；一般浮点数据应按精度约定设置误差容限 |

本机用 PyTorch 2.8.0 CPU 版实测：

```text
1x1 @ 1x1: 6 commands, 1 MMA, 12 DMA bytes, OK
4x4 @ 4x4: 6 commands, 1 MMA, 192 DMA bytes, OK
3x5 @ 5x6: 18 commands, 4 MMA, 312 DMA bytes, OK
7x9 @ 9x5: 48 commands, 12 MMA, 1004 DMA bytes, OK
```

看第三行就能理解编译器为什么这样排命令。输出 3×6 要切成两块，K=5 也要分成两段。**每个输出块**发出 `CLEAR → (LD_A, LD_B, MMA) × 2 → RELU → ST_C`，所以共 18 条。这个循环顺序让 A 的 15 个元素读了两次，B 共读 30 个元素，C 写 18 个元素，外存搬运量为 `(2×15 + 30 + 18) × 4 = 312` 字节。若设备每条 MMA 始终算满 4³ 个乘加，那么这一例有用的是 3×5×6 = 90 个乘加，发出了 4×4³ = 256 个乘加的位置。这个比值描述补零带来的空算，实际时延还取决于微架构。[完整可运行示例](./demos/npu_demo.py)

### 9.3 怎样从这个例子走向自己的设计？

| 下一步想回答的问题 | 最小改动 | 怎样判断这一步完成了 |
|---|---|---|
| 多一点 SRAM 值不值得？ | 让两个输出块同时保有各自的 Acc，调整 K 循环，让相邻输出块复用同一块 A | 同一例子中 A 只读一次，理论外存载荷从 312 降为 252 字节，多占一个 64 字节 Acc 槽。用命令计数和数值对照验证 |
| 芯片更适合哪些模型？ | 选一个目标模型，收集其常见矩阵尺寸。比较块宽、数据精度、SRAM 容量和 DMA 粒度 | 记录有用乘加占比、外存字节和峰值片上容量。若引入 INT8，还要约定累加位宽、量化尺度、舍入与饱和，并对比精度 |
| 何时接入 MLIR？ | 当第二种计算（如带偏置的矩阵乘法）也要共享分块和内存规划时，可用 `linalg.matmul` 等表示计算，再降到自定义 `npu` 方言或命令描述。导入 `torch.export` 的图需要单独实现支持的算子映射 | 同一组样例经新管线生成的命令可由现有模拟器执行；保存各阶段 IR，能定位差异。[MLIR 方言转换](../../../llvm-project/mlir/docs/DialectConversion.md) |
| 何时需要 RTL 或 FPGA？ | 给已验证的命令定义字段宽度、地址、行步幅、对齐、依赖和完成通知；先实现搬运和一块 MMA，再加异步队列、等待和双缓冲 | 同一条命令流交给模拟器和 RTL，比较结果、写入范围和完成顺序。要估算性能，再加入 DMA 带宽、启动开销、阵列吞吐和资源争用的周期模型 |

如果目标是 **PyTorch 模型自动生成 NPU 命令**，先从 `torch.export → 命令流` 走通，再按需要接 `torch.compile`。如果目标是 **允许开发者手写块级 kernel**，才需要考虑把 Triton 当作另一个前端。设备接收命令队列时可以直接输出命令描述；当你设计了可编程标量核、需要为它生成机器码时，LLVM 后端才进入那条指令生成路径。当前原型使用指令级功能模拟，未建模周期、功耗、主机传输或 RTL。

## 10. 跟踪同一个加法：从 PyTorch 到机器指令，再换成自己的 NPU

输入固定为两个连续的 130 元素 FP32 向量，输出是 `z = x + y`。选 130 是为了同时看到正常数据和尾块：如果每个 Triton 实例处理 128 个元素，就要启动两个实例，第二个实例只允许访问下标 128 和 129。

### 10.1 谁生成 Triton 代码？

```mermaid
flowchart TD
  py["PyTorch：return x + y"] --> dyn["有 NVIDIA GPU：torch.compile 捕获图"]
  dyn --> ind["Inductor 调度逐元素计算，选择实现"]
  ind -->|选择 Triton 时| kernel["块级 kernel：求下标、带掩码读、加、写"]
  py --> exp["离线实验：torch.export 捕获 aten.add.Tensor"]
  exp --> rule["教学规则：识别这个图，选择手写的 add_tile"]
  rule --> kernel
  kernel --> tt["TTIR → 带线程布局的 TTGIR"]
  tt --> ll["降低到 LLVM 方言及目标操作，再翻译成 LLVM IR"]
  ll --> ptx["LLVM NVPTX 后端输出 PTX"]
  ptx --> sass["ptxas 编码成 cubin；反汇编可见 SASS 指令"]
```

两条路径表达同一个加法。平时对 PyTorch 函数调用 `torch.compile`，由 Inductor 决定 kernel 边界和实现，也可以调用现成算子。为了在没有 GPU 时仍能复现，本实验让 `torch.export` 导出真实图，只匹配两个参数直接传给 `aten.add.Tensor` 并返回其结果的形式，然后显式选择教学 kernel。**下面的逐层输出来自这条离线路径**；GPU 上由 Inductor 生成的代码可能采用不同的块大小和下标写法。[完整脚本 trace_add.py](./demos/trace_add.py)

### 10.2 逐层读：找到同一次加法，再找尾块的保护

以下为 Linux 上 PyTorch 2.8.0 CPU 版、Triton 3.4.0、目标 NVIDIA `sm_80` 的实际离线编译产物。表中摘掉了调试位置等无关字段。

| 打开哪一层 | 本次产物里的内容 | 这一层决定了什么 |
|---|---|---|
| PyTorch 导出图 | `call_function[target=torch.ops.aten.add.Tensor](args = (%x, %y), kwargs = {})` | 对两张张量做加法。这个节点还没有线程编号、寄存器或机器指令 |
| Triton 核函数 | `i = program_id * 128 + arange(0, 128)`，两次带掩码的 `tl.load`，然后 `tl.store(z + i, a + b, mask=i < n)` | 把全向量工作划成块，明确每个实例使用哪些地址。括号中的表达式仍然同时描述 128 个逻辑元素 |
| TTIR | `%15 = arith.addf %9, %12 : tensor<128xf32>` | 加法作用在块上。往上追两个输入能找到两条 `tt.load` 和生成掩码的 `arith.cmpi` |
| TTGIR | `tensor<128xf32, #blocked>`；此处布局为 `sizePerThread=[1]`、`threadsPerWarp=[32]`、`warpsPerCTA=[4]` | 这次编译把 128 个逻辑元素分给 4 组、每组 32 个线程，每个线程处理一个元素。换布局会改变分工 |
| LLVM IR（`llir`） | `%20 = fadd float %15, %18` | 现在描述单个线程的标量加法。周围的 `llvm.nvvm.read.ptx.sreg.*` 读取块和线程编号，`getelementptr float` 计算地址；本次带掩码读写已降为带谓词的内联 PTX |
| PTX | `add.f32 %r5, %r1, %r3;`，前后有 `@%p1 ld.global.b32` 和 `@%p1 st.global.b32` | LLVM 的 NVPTX 后端输出 NVIDIA 虚拟指令；`%p1` 表示当前位置有效。PTX 操作数还可以由汇编器重新分配 |
| cubin 反汇编（SASS） | `FADD R9, R9, R8` | NVIDIA 的 `ptxas` 完成最终编码。这里看到的是为指定芯片架构生成的寄存器操作和指令 |

**读尾块时要连着看几行。** 本次 SASS 节选如下，省略了参数读取和地址计算：

```text
ISETP.GE.AND P0, PT, R0.reuse, c[0x0][0x178], PT ;
@!P0 LDG.E R8, [R2.64] ;
@!P0 LDG.E R9, [R4.64] ;
FADD R9, R9, R8 ;
@P0 EXIT ;
STG.E [R6.64], R9 ;
```

这里 `P0` 对应“下标越界”，与 PTX 中表示“下标有效”的谓词方向相反。有效线程读取两个 FP32 值、相加并写回。无效线程跳过读取，在写回之前退出。单看最后一行会以为写回丢了掩码，连着看 `@P0 EXIT` 才能看到原来的语义仍然成立。

### 10.3 在 Linux 上复现

在装有上述版本 PyTorch 和 Triton 的环境里，从手册目录运行：

```bash
python demos/trace_add.py --out add_ir
rg -n 'arith.addf|tt.load|tt.store' add_ir/add.ttir
rg -n 'ttg.blocked|arith.addf' add_ir/add.ttgir
rg -n 'fadd|ld.global|st.global' add_ir/add.llir
rg -n 'add.f32|ld.global|st.global' add_ir/add.ptx
```

如已安装 CUDA 的 `nvdisasm`，运行 `nvdisasm add_ir/add.cubin`。本次使用的 Triton 3.4.0 Linux wheel 也附带该工具，可以直接调用：

```bash
nvdisasm_bin=$(python -c 'from pathlib import Path; import triton; print(Path(triton.__file__).parent / "backends/nvidia/bin/nvdisasm")')
"$nvdisasm_bin" add_ir/add.cubin | rg 'LDG|FADD|EXIT|STG'
```

有受支持的 NVIDIA GPU 和 CUDA 版 PyTorch 时，脚本的 `--gpu` 模式运行同一段 `Add.forward`，使用真实 Inductor 后端并与 eager 数值逐项比较。可在新 shell 中使用临时缓存观察首次编译：

```bash
export TORCHINDUCTOR_CACHE_DIR=$(mktemp -d)
export TRITON_CACHE_DIR=$(mktemp -d)
TORCH_LOGS="output_code" TRITON_KERNEL_DUMP=1 TRITON_DUMP_DIR="$PWD/gpu_ir" \
    python demos/trace_add.py --gpu 2>inductor.log
```

在 `inductor.log` 查生成的包装代码，以及是否出现 Triton kernel；若走 Triton，再看 `gpu_ir` 中对应的阶段产物。此处验证了离线编译和 cubin 反汇编，GPU 模式需在有卡环境执行。

### 10.4 换成 NPU：以同一条加法划分 Triton 与 LLVM 的修改

第一件事是决定**哪一层输出就是硬件能消费的程序**。以下假设 NPU 有外存、片上 SRAM 和能做逐元素加法的向量单元；第 9 节的模拟器当前只有块乘加、ReLU 等命令，要运行这里的向量加法，需要补上向量加法能力。

| 部分 | 命令队列型 NPU（DMA + SRAM + 向量单元） | 可编程 ISA 型 NPU（取指、寄存器、机器码） |
|---|---|---|
| **Triton 表示和 lowering** | 复用前端和支持的 TTIR；把 `tt.load → arith.addf → tt.store` 的数据流映射成外存搬入、片上向量加、结果搬出。Pass 决定分块、缓冲区、地址、依赖和尾块。若无对应线程模型，可直接转目标方言 | 将逻辑块分给实际硬件通道或迭代，降低实例编号、地址空间和掩码。普通加法可产生 LLVM 标量或向量 `fadd`；特殊 DMA、等待、矩阵操作需有表示其副作用的目标操作或 intrinsic |
| **LLVM 要做什么** | 输出若已是固件可执行的命令描述符，可在 Triton/MLIR 后端直接序列化，或调用厂商工具链。此路径可以不改 LLVM；若另有可编程控制核，可只对那一段用 LLVM | 已有兼容 LLVM Target 时扩展它；全新 ISA 则在 `llvm/lib/Target/<目标>/` 建后端。为示例至少描述寄存器类、加法与访存指令、合法类型和指令选择、入口参数 ABI，以及汇编或编码。若硬件是 4 通道 FP32，可把合法的 `<4 x float> fadd` 选为自己的 `VADD.F32`；逻辑 128 元素还要分解到合法宽度 |
| **从编译器到设备** | `BaseBackend.add_stages` 注册目标各阶段，最后交付命令缓冲区及元数据；launcher 传基址、形状和队列，并处理完成通知 | 后端输出能被 loader 识别的代码对象；运行时传参、加载入口并启动。若沿用外部汇编器可先输出汇编，直接写目标文件时再实现所需的 MC 编码与重定位 |
| **怎样验收** | 给模拟器加入向量加和有界 DMA，记录每次外存读写范围；同一组 130 元素的输入要与 PyTorch 对上 | 先测 `LLVM IR → 目标汇编/机器码`，再测 `TTIR → LLVM IR` 的地址与掩码。用 ISA 模拟器执行生成物，检查数值及越界访问 |

**同一条加法，在两种 NPU 上分别降到哪里？** 两条路径都是第 10.4 节的设计示例。图中 `len` 是当前块可安全访问的元素数。

```mermaid
flowchart TD
  tt["Triton：有掩码的 load → 加法 → store"]
  tt --> tile["命令队列型：决定外存范围、片上槽位和 len"]
  tt --> lanes["可编程 ISA 型：映射通道、地址和有效掩码"]
  tile --> cmd["发出 DMA 读 X、Y → VADD → DMA 写 Z"]
  cmd --> queue["运行时提交命令缓冲区"]
  lanes --> ir["LLVM IR：合法宽度的 fadd 或目标 intrinsic"]
  ir --> target["LLVM Target：选择指令、分配寄存器、编码"]
  target --> loader["运行时加载代码并启动"]
```

**把掩码翻译成硬件确实能做的事。** 假设教学目标仍是 4 个 FP32 一块，命令有长度字段、DMA 顺序完成，那么 130 个元素分成 32 个完整块和一个尾块。尾块从元素 128（字节偏移 512）开始，分别从 X、Y 搬入 **8 字节**，算两个有效结果，再向 Z 写回 **8 字节**。如果向量单元固定算四路，可把多余的片上通道填零；外存边界仍由 DMA 保证。若 DMA 只能整块传输，需要实现更小粒度的尾块路径，或定义并验证外存填充和写回契约。异步 DMA 还需要依赖或等待，保证计算发生在搬入之后、回写发生在计算之后。

**从哪里动手。** 在本地 Triton 中先读 `make_ttgir`、`make_llir`、`make_ptx`，分清哪些规则只服务 NVIDIA；为自己的目标实现插件的 `compiler.py` 与 `driver.py`。若选 LLVM ISA 路线，从一段最小的向量加法 IR 开始验证自己的 Target，再把 Triton 输出接过来。若还要让普通 PyTorch 的 Inductor 自动使用新设备，另按第 8.4 节接入设备和代码生成。[Triton 后端接口](../../../triton/python/triton/backends/compiler.py) · [NVIDIA 管线](../../../triton/third_party/nvidia/backend/compiler.py) · [NVPTX 指令选择](../../../llvm-project/llvm/lib/Target/NVPTX/NVPTXISelDAGToDAG.cpp) · [LLVM 后端与自定义指令集手册](../llvm/LLVM后端与自定义指令集.md)

## 11. 同一个计算怎样既拆分又融合？

先看第 9 节的 `C = torch.relu(A @ B)`。PyTorch 图里只有 **MatMul 和 ReLU 两个算子**。矩阵太大时，一个矩阵乘法要拆成许多小块才能执行；每个输出块算完后，却可以立刻在片上做 ReLU。**拆分选择工作粒度，融合选择中间结果在哪里被消费。** 这两个决定可以同时发生。

### 11.1 “拆”有三个层次

| 变化 | 例子 | 怎样从产物里辨认 |
|---|---|---|
| 算子分解（decomposition） | 用行最大值、减法、指数、行求和、除法表达数值稳定的 Softmax | 图或 IR 出现更多基础运算。编译器随后仍能把它们放进同一个 kernel |
| 分块（tiling） | 一个大的 `A @ B` 被分成多个输出块，每块又沿 K 维分成若干次乘加 | 在 Triton 中可看到多个程序实例或实例内循环，在 NPU 中看到多条 `MMA`。一次 kernel 启动可以包含很多实例 |
| 分阶段执行（kernel splitting） | 不同实例同时计算同一输出的不同 K 段，各自写出部分和；后续 kernel 汇总这些值 | 有跨阶段保存的中间量和执行依赖。若两个阶段位于同一有序设备流，可利用流顺序，无须每次都让 CPU 等待 |

反过来看，第 7 节的 `torch.relu(x + y) * 2` 是最直观的**生产者与消费者融合**。加法生产第 i 个和，ReLU 立即消费它，乘法再消费 ReLU 的结果；处理第 i 项的线程已经有全部输入。融合后可以读 `x[i], y[i]` 一次，在局部值上连算三步，只写最终的元素。原先三步分别执行时，中间张量各有一次写出和读回。对于 N 个 FP32 元素，这个教学模型的读写量从 `7N × 4` 下降到 `3N × 4` 字节。

**逐元素融合示意。** 箭头中标出需要传到下一个计算的值。下方融合路径以 GPU 后端选择 Triton 为例。

```mermaid
flowchart TD
  graphop["PyTorch 图：加法 → ReLU → 乘 2"]
  graphop --> k1["分开执行：加法 kernel"]
  k1 --> t1["写出 s，下一核读回 s"]
  t1 --> k2["ReLU kernel"]
  k2 --> t2["写出 r，下一核读回 r"]
  t2 --> k3["乘法 kernel → 写最终输出"]
  graphop --> fused["Inductor 将三个逐元素操作放进一个 kernel"]
  fused --> local["Triton：读 x、y → 局部求和 → 截零 → 乘 2 → 写输出"]
  local --> code["LLVM 与目标工具链生成这个 kernel 的多条指令"]
```

**哪一层负责？** 在 `torch.compile` 的常见路径中，Inductor 根据图的依赖和设备能力组织计算、决定 kernel 边界。选择 Triton 后，各实例怎样处理数据块写进 kernel，后端再安排元素布局、访存和指令。LLVM 继续优化传入的低层代码并做目标指令选择。若要确认三个 PyTorch 节点是否融合，先看包装代码里有几次 kernel 调用，再看其中是否直接使用中间值。第 7.4 节的 CPU 日志就展示了三个节点对应一次调用；第 10 节解释了一个 kernel 内仍会生成多条指令。[PyTorch 2.8 的融合调度实现](https://github.com/pytorch/pytorch/blob/v2.8.0/torch/_inductor/scheduler.py)

### 11.2 矩阵乘加 ReLU：沿哪一维可以拆，在哪一步可以融合？

设 `A[3,5] @ B[5,6]`，NPU 每次最多计算一个 4×4 块。输出是 3×6，所以按列切成两个有效输出块，形状分别为 3×4 和 3×2。它们写到不同位置，可以独立计算。每个块的 K 维还要切成 4 和 1 两段：两次 `MMA` 更新的是**同一个**累加器。两段贡献都到齐后，这个块里的 ReLU 才能做。

**沿着输出块找它的输入。** 下标从 0 开始；每个乘积都使用 A 对应的列和 B 对应的行，箭头右侧是片上累加得到的有效块形状。

```mermaid
flowchart TD
  subgraph left["左输出块：取 B 的列 0～3"]
    l0["K=0～3：A 的 3×4 块 × B 的 4×4 块"] --> sL["累加同一 3×4 块"]
    l1["K=4：A 的 3×1 块 × B 的 1×4 块"] --> sL
    sL --> rL["片上 ReLU → 写 C 的列 0～3"]
  end
  subgraph right["右输出块：取 B 的列 4～5"]
    r0["K=0～3：A 的 3×4 块 × B 的 4×2 块"] --> sR["累加同一 3×2 块"]
    r1["K=4：A 的 3×1 块 × B 的 1×2 块"] --> sR
    sR --> rR["片上 ReLU → 写 C 的列 4～5"]
  end
  rL --> out["C：3 行 × 6 列"]
  rR --> out
```

为什么不能在每次 `MMA` 后都做 ReLU？取一个输出元素，两个 K 段的贡献分别为 −3 和 +5。正确结果是 `relu(−3 + 5) = 2`。若第一段结束就把 −3 截成 0，最终会得到 5。这个反例告诉我们，**可以把 ReLU 融合到矩阵乘的收尾（epilogue），位置必须在该输出的完整归约之后**。

如果要用多个独立实例并行处理同一块的 K 段（split-K），可以先分别写出部分和，再由后续 kernel 把它们相加。此时 ReLU 应跟最终汇总阶段融合。拆开可能增加并行度，也会增加部分和的存储、访存和同步成本；浮点求和顺序变化时还要检查允许的数值误差。

**同一个输出元素，改用 split-K 时的时间顺序。** 图中取前面的 −3 和 +5。第一阶段的两个实例独立运行，第二阶段等两份部分和都可用后才能开始。

```mermaid
flowchart LR
  subgraph k1["第一次启动：计算部分和"]
    p["实例甲：K 的前 4 项 → −3"]
    q["实例乙：K 的最后 1 项 → +5"]
  end
  p --> a["写部分和 P"]
  q --> b["写部分和 Q"]
  subgraph k2["第二次启动：汇总并激活"]
    sum["读 P、Q：−3 + 5 = 2"] --> relu["ReLU 得到 2 → 写最终 C"]
  end
  a --> sum
  b --> sum
```

### 11.3 在同一台教学 NPU 上切换两种计划

[npu_demo.py](./demos/npu_demo.py) 的 `compile_graph` 接受 `fuse_relu` 开关。两条路径使用相同的输入、分块、三个 SRAM 槽和模拟器。分开执行时先把未激活的矩阵写到外存 C，再逐块读回做原地 ReLU；融合时直接消费片上累加器。

在第 9 节的 Linux CPU 环境中，从本手册目录执行：

```bash
python - <<'PY'
import torch
from demos.npu_demo import MatmulRelu, compile_graph, simulate

torch.manual_seed(0)
a = torch.randint(-3, 4, (3, 5)).float()
b = torch.randint(-3, 4, (5, 6)).float()
model = MatmulRelu()
graph = torch.export.export(model, (a, b))
for fused in (False, True):
    commands = compile_graph(graph, tile=4, fuse_relu=fused)
    out, nbytes = simulate(commands, a, b, tile=4)
    torch.testing.assert_close(out, model(a, b), rtol=0, atol=0)
    print(fused, len(commands), sum(c.op == "MMA" for c in commands), nbytes)
PY
```

| CPU 功能模拟实测 | 总命令数 | 块乘加次数 | 外存搬运 |
|---|---:|---:|---:|
| 矩阵乘和 ReLU 分开 | 22 | 4 | 456 字节 |
| 每个输出块在片上融合 ReLU | 18 | 4 | 312 字节 |

**把实测字节标到搬运箭头上。** 每支箭头汇总全部输出块的同类传输；向右是从外存读到片上，向左是写回外存。

```mermaid
sequenceDiagram
  participant D as 外存
  participant S as 片上 SRAM 与计算单元
  alt 矩阵乘、ReLU 分开执行
    D->>S: 读取 A、B，共 240 字节
    S->>D: 写未激活的 C，72 字节
    D->>S: 读回 C，72 字节
    S->>D: 写激活后的 C，72 字节
    Note over D,S: 合计 456 字节
  else ReLU 融合到每个输出块的末尾
    D->>S: 读取 A、B，共 240 字节
    Note right of S: 完整累加后就地做 ReLU
    S->>D: 写激活后的 C，72 字节
    Note over D,S: 合计 312 字节
  end
```

省下的 `456 − 312 = 144` 字节，恰是 `3 × 6 × 4` 字节中间矩阵的一次写回和一次读回。两种方案最后都写出 C，算术工作量相同。这个模拟器统计命令和字节；芯片上的实际速度还会受到 DMA 和计算能否重叠、片上资源占用等因素影响。

### 11.4 设计自己的编译器时，如何决定边界？

1. **先画依赖。** 若某个结果还有其他使用者，融合一个消费者后，其他使用者仍需获得这个结果。可以一起融合、保留中间张量，或在计算足够便宜时重算。对于归约、原地写入和别名指向同一存储的张量，要保留读写顺序与数值语义。
2. **再看硬件能不能在同一块内做完。** Triton 的行 Softmax 是一个现成例子：一行数据能放进一个程序实例的资源范围时，最大值、指数、求和与除法可以就地完成。若一行需要多个实例协作，分段最大值和分段指数和都得按共同基准合并，归一化不能直接使用各段自己的分母。此时可以分阶段或采用在线归约算法。[Triton 行 Softmax 教程](../../../triton/python/tutorials/02-fused-softmax.py)
3. **最后衡量收益。** 给 NPU 编译器保留“融合”和“分开”两份合法计划，先比较外存字节、片上峰值与可用并行度。融合导致寄存器溢出、占满 SRAM，或者会放弃高效的厂商矩阵乘实现时，分开也可能更快。先用参考实现验证结果，有了目标机再计时决定。

**用一行四个零看清 Softmax 的归约依赖。** 行最大值是 0，四个指数都等于 1。这个简例只展示分母的合并；一般输入仍需先取得共同的最大值，或在合并时校正各段的指数尺度。

```mermaid
flowchart TD
  row["一行输入：0，0，0，0"] --> l["左半行：指数之和 1 + 1 = 2"]
  row --> r["右半行：指数之和 1 + 1 = 2"]
  l --> denom["整行分母：2 + 2 = 4"]
  r --> denom
  denom --> norm["把分母 4 用于两段：每个输出都是 1/4"]
```

在自研 NPU 上，若输入来自 PyTorch，图编译器可以识别 `MatMul → ReLU` 并提议融合；若输入已经是 Triton 或 MLIR，则要从块级数据依赖识别等价模式。目标 lowering 负责选择合法的 tile、累加顺序与 SRAM 生命周期，最后可以发两条相邻的 `MMA`、`RELU` 命令来完成融合。硬件若额外提供带激活的矩阵指令，还可以在更低层做指令选择。省去中间张量和得到一条专用指令，是两个可以分别验证的结果。
