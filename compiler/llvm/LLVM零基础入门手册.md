# LLVM 零基础入门手册

> 目标读者：完全不了解 LLVM，希望先建立整体认识，再逐步阅读源码的人。
>
> 本手册以 Linux 和 ELF 为主。Windows、Mach-O、COFF 等平台细节不在本文展开。
>
> 文中的流程图使用 Mermaid。Markdown 阅读器需要支持 Mermaid 才能显示图形。

## 1. 先用一句话理解 LLVM

LLVM 是一组可复用的编译器基础设施。它提供中间表示、优化框架、目标机器代码生成、汇编和目标文件处理、链接器、运行时库以及大量开发工具。

LLVM 本身不是只能编译 C/C++ 的一个命令。Clang、LLD、compiler-rt 和 libc++ 等项目与 LLVM 共享基础设施，组成一套完整的编译工具链。

### LLVM 总体架构：一段程序经过哪些模块？

从左上方的 C/C++ 入口沿实线读，可以跟完一个 Linux 程序的编译过程。另一条入口展示使用 MLIR 的编译器如何接入 LLVM。虚线表示驱动调度或分析信息，箭头上的文件名表示可以实际打开的产物。

```mermaid
flowchart TD
  subgraph front["语言前端与可选入口"]
    c["C / C++"] --> clangfe["Clang：预处理、解析、类型检查，构建 AST"]
    clangfe --> cg["Clang CodeGen：把 AST 翻译为 IR"]
    tensor["张量程序等"] --> mlir["MLIR：在不同方言上优化、逐级转换"]
  end
  subgraph core["LLVM 核心库"]
    ir["LLVM IR：函数、基本块、指令"] --> opt["中端：PassManager 运行变换"]
    analysis["Analysis：循环、别名等信息"] -.-> opt
    opt -->|优化后的 IR| back["后端 CodeGen + Target：指令选择、调度、寄存器分配"]
    back -->|机器指令| mc["MC：输出汇编或编码为目标文件"]
  end
  cg -->|LLVM IR| ir
  mlir -->|经 LLVM 方言翻译| ir
  mc -->|ELF .o| lld["LLD：解析符号、布局、重定位"]
  libs["启动文件与所需的库，如 libc、compiler-rt"] --> lld
  lld -->|ELF 可执行文件| run["Linux 装载程序，CPU 执行；按需加载共享库"]
  driver["clang 命令：Driver 组织本次编译"] -.-> clangfe
  driver -.->|选择链接器| lld
```

**怎样把图对应到命令？** 第 2 节用 `clang` 从 C 走到 ELF。第 26 节把边界拆开，用 `opt` 单独观察中端、`llc` 单独观察后端、`llvm-objdump` 查看目标文件里的指令。平时一条 `clang` 命令就能使用相应的库，磁盘上的中间文件是为观察而显式导出的。

从源码走到运行，可以按下面四部分阅读。

| 层次 | 主要问题 | LLVM 中常见组件 |
|---|---|---|
| 前端 | 源代码是什么意思 | Clang、语言前端、AST、Sema |
| 中端 | 怎样让程序更高效 | LLVM IR、Analysis、Transforms、PassManager |
| 后端 | 怎样变成目标 CPU 指令 | CodeGen、Target、MC、汇编器 |
| 链接和运行时 | 怎样组成 Linux 程序并运行 | LLD、ELF、compiler-rt、libc |

### 1.1 阅读 MLIR 和 AI 编译器前先认识这些词

前面的架构图说到 MLIR、方言和张量。先把它们放在一条链上。**MLIR 是一种可以容纳多种方言的编译器基础设施**，不是只有一种固定写法的 IR。每个编译阶段都可以选择合适的方言，Pass 再把操作逐步改写到更低层。

```mermaid
flowchart LR
  source["模型或源程序"] --> op["操作 operation：做一件事"]
  op --> dialect["方言 dialect：给一类操作定义名字和规则"]
  dialect --> pass["Pass：检查或改写操作"]
  pass --> value["SSA 值和类型"]
  value --> tensor["tensor：由值表示的张量"]
  tensor --> buffer["memref：对内存的带形状视图"]
  buffer --> low["scf / arith / vector / llvm 方言"]
  low --> llvmir["LLVM IR"]
  llvmir --> machine["机器指令"]
```

#### `tensor` 和 `memref` 的区别

| 术语 | 先用一句话理解 | 例子 | 主要表示 |
|---|---|---|---|
| `tensor` 类型 | 一个由 SSA 值表示的多维数据结果 | `tensor<2x3xf32>` | “这次计算产生了什么值” |
| `memref` 类型 | 一块内存的多维视图 | `memref<2x3xf32>` | “怎样找到并访问这块数据” |
| `memref.load` | 按下标从内存读一个元素 | `memref.load %A[%i, %k]` | 读取 |
| `memref.store` | 按下标把元素写回内存 | `memref.store %x, %C[%i, %j]` | 写入 |

可以把 `memref<2x3xf32>` 想成“一个二维浮点数组的访问说明”。它知道元素类型、形状、步长、偏移和可选的地址空间。**memref 不是 C++ 容器，也不自动表示一次内存分配。** 内存可能来自函数参数、`memref.alloc`、运行时或设备内存管理器。动态形状的 memref 还会携带运行时的尺寸和步长。

`tensor` 更适合表达值之间的关系。`memref` 更适合表达实际访存，因此需要考虑别名、读写顺序、对齐、步长和地址空间。**bufferization（缓冲化）就是把张量值映射到可寻址内存视图的过程。** 它要判断哪些结果可以复用同一块内存，哪些位置必须复制。

```mermaid
flowchart TD
  tensor["tensor<2x3xf32>：一个计算结果"] -->|bufferization| memref["memref<2x3xf32>：怎样找到这块数据"]
  memref --> load["memref.load A[i,k]"]
  memref --> store["memref.store C[i,j]"]
  load --> arith["arith.mulf / arith.addf"]
  arith --> store
```

#### 方言、操作、类型和属性

| 词 | 含义 | 代码中的样子 |
|---|---|---|
| 方言 dialect | 一组操作、类型、属性和验证规则 | `linalg` |
| 操作 operation | IR 中的一条计算或控制结构 | `linalg.matmul` |
| 类型 type | 描述值的精度、形状和表示方式 | `i32`、`f32`、`tensor<2x3xf32>` |
| 属性 attribute | 附着在操作上的编译时信息 | 布局、分块大小、字符串选项 |
| 区域 region | 操作内部包含的一段操作列表 | 函数体、循环体 |
| 基本块 block | 区域中的一段直线控制流 | 以入口参数开始，以跳转或返回结束 |
| SSA 值 | 一次定义、按名字被后续操作使用的值 | `%sum`、`%arg0` |
| 接口 interface | 供通用 Pass 查询的一项能力 | 提供索引映射、支持循环变换 |

读 `linalg.matmul` 时，不要只记住它是“矩阵乘法”。还要问四件事。它接收哪些操作数，结果是什么类型，哪一条轴是归约轴，输出是产生新张量还是写入已有缓冲区。操作的验证规则会检查这些条件，例如 A 的列数必须等于 B 的行数。

#### 常见方言各自负责什么

| 方言 | 初学者理解 | 常见操作 |
|---|---|---|
| `builtin` | 模块和 MLIR 的基础容器 | `builtin.module` |
| `func` | 函数、参数和返回 | `func.func`、`func.return` |
| `arith` | 整数和浮点算术、常量 | `arith.constant`、`arith.addi`、`arith.mulf` |
| `linalg` | 带索引关系的线性代数和张量计算 | `linalg.matmul`、`linalg.generic` |
| `tensor` | 张量切片、拼接和形状相关操作 | `tensor.extract_slice` |
| `memref` | 带形状和布局的内存访问 | `memref.load`、`memref.store` |
| `scf` | 结构化循环和条件 | `scf.for`、`scf.if` |
| `affine` | 可分析的仿射下标和循环 | `affine.for`、`affine.apply` |
| `vector` | 面向向量的加载、计算和归约 | `vector.transfer_read`、`vector.contract` |
| `gpu` / `nvgpu` | GPU 线程、共享内存和矩阵指令 | `gpu.launch`、`nvgpu.mma.sync` |
| `llvm` | 用 MLIR 语法承载 LLVM 的指针、基本块和指令 | `llvm.load`、`llvm.getelementptr`、`llvm.add` |

方言不是一门完全独立的编程语言。不同方言的操作可以放在同一个模块里，通过 SSA 值和类型连接。`arith.addi` 在高层表示普通整数加法，转成 `llvm.add` 后语义相同，但程序已经更接近 LLVM IR。

#### `lowering`、`conversion`、`legalize` 和 `canonicalize`

| 词 | 作用 | 具体例子 |
|---|---|---|
| lowering | 把高层语义改写为更低层表示 | `linalg.matmul` 变成循环和访存 |
| conversion | 按目标方言和规则做一组 lowering | `arith.addi` 转为 `llvm.add` |
| legalize | 让操作和类型符合目标支持范围 | 不支持某种向量类型时拆分或走回退路径 |
| canonicalize | 用通用规则消除冗余、统一写法 | `x + 0` 化简为 `x` |
| bufferization | 把张量值映射到内存视图 | `tensor<2x3xf32>` 变为带步长的 `memref` |

这些词描述的是不同目标，不是五种固定的文件格式。AI 编译器通常会多次 lowering，先保留矩阵结构做分块，再决定内存和循环，最后才转成 LLVM 方言和 LLVM IR。

#### 一条最小例子

```mlir
func.func @add(%a: i32, %b: i32) -> i32 {
  %sum = arith.addi %a, %b : i32
  func.return %sum : i32
}
```

- `func.func` 是 `func` 方言的操作。
- `arith.addi` 是 `arith` 方言的操作。
- `i32` 是类型，不是方言。
- `%sum` 是 SSA 值，不是变量地址。
- 只转换算术的 Pass 可以把 `arith.addi` 改成 `llvm.add`，同时保留 `func.func`。
- 再运行函数转换后，才会得到 `llvm.func`，随后才能翻译成 LLVM IR。

在 Triton 中看到 `tt.load`、`tt.store`、`tt.dot` 时也按这个办法读。`tt` 是 Triton 方言，操作表达 Triton 的语义，布局属性描述数据怎样分给 GPU 线程，后续 Pass 再把它们降到 GPU、LLVM 和目标后端表示。

## 2. 从编译一个 C 文件开始

本节使用 x86-64 Linux 和同一版本的 `clang`、`llvm-readobj`、`llvm-objdump`。如果发行版命令带版本号（例如 `clang-18`），下文用对应版本替换；如果从源码构建，工具在 `build/bin/` 下。下文只摘出要对照的行，寄存器拼写、地址和符号编号可能随工具版本改变。

在空目录里，把下面的代码保存为 `hello.c`。`main` 用退出状态表示加法是否正确。

```c
#define EXPECTED 5

int add(int a, int b) {
  return a + b;
}

int main(void) {
  return add(2, 3) == EXPECTED ? 0 : 1;
}
```

下面从同一份 C 源码分别停在各阶段。`-o 文件名` 指定写到哪里；这些写文件的命令成功时通常很安静。用编辑器打开 `.i`、`.ll`、`.s`，用最后两条工具命令读二进制 `.o`。

```bash
# 预处理，展开宏和头文件
clang -E hello.c -o hello.i

# 生成原始 IR，允许第 6 节用 opt 单独优化
clang -S -emit-llvm -O0 -Xclang -disable-O0-optnone hello.c -o hello.ll

# 优化后仍输出 LLVM IR
clang -S -emit-llvm -O2 hello.c -o hello-O2.ll

# 只生成汇编
clang -S -O2 hello.c -o hello.s

# 生成目标文件
clang -c -O2 hello.c -o hello.o

# 由驱动完成编译、汇编和链接
clang hello.c -O2 -o hello

# 运行可执行文件，然后显示刚才的退出状态
./hello
echo "$?"

# 读取目标文件结构，再反汇编
llvm-readobj -h -S -r hello.o
llvm-objdump -d hello.o
```

| 停在哪一步 | 选项为什么这样写 | 结果中看哪里（x86-64，节选） |
|---|---|---|
| 预处理 → `hello.i` | `-E` 在宏展开后停止 | `main` 中出现 `add(2, 3) == 5`，`EXPECTED` 已替换为字面量 |
| 前端 → `hello.ll` | `-S -emit-llvm` 组合要求文本 IR；`-O0` 关闭常规优化；`-Xclang` 把下一项交给前端，`-disable-O0-optnone` 让第 6 节的 Pass 能处理这些函数 | `add` 中有 `alloca i32`、`store`、`load`、`add nsw i32`。`main` 中能看到 `call i32 @add` |
| 中端 → `hello-O2.ll` | 保留 `-S -emit-llvm`，改用 `-O2` 运行优化管线 | `add` 的两个参数直接参与加法；`main` 只需 `ret i32 0`，因为这里的调用结果在编译期已知 |
| 后端 → `hello.s` | `clang -S` 默认输出目标汇编，`-O2` 保持同一优化级别 | 在 `add:` 下能看到 `leal (%rdi,%rsi), %eax` 和 `retq`。两个参数的和进入返回寄存器 |
| 汇编 → `hello.o` | `-c` 生成可重定位目标文件，到链接前停止 | 用下方的 `llvm-objdump` 可在 `<add>` 下看到字节 `8d 04 37`，与上一行的 `leal` 对应 |
| 链接 → `hello` | 没有指定停止阶段，驱动完成链接；`-O2` 作用于从源码编译的部分 | 得到带程序入口的 ELF。`./hello` 运行它，终端无正文；紧接着 `echo "$?"` 打印 `0`，即检查通过 |
| 查看 `hello.o` 的结构 | `llvm-readobj -h` 看文件头，`-S` 看节，`-r` 看重定位 | `Type: Relocatable` 表示可重定位目标文件；`.text` 是代码节 |
| 查看 `hello.o` 的指令 | `llvm-objdump -d` 反汇编代码节 | 每行并排显示地址、机器字节、助记符，例如 `8d 04 37` 对应加法，`c3` 对应返回 |

同一个 `-S` 要结合工具读。对 `clang`，它控制编译停在哪种文本产物；对 `llvm-readobj`，它选择显示节表。

```mermaid
flowchart TD
  c["hello.c"] --> preprocess["clang -E，预处理"]
  preprocess --> i["hello.i"]
  i --> frontend["Clang 解析和语义检查"]
  frontend --> ll["hello.ll，LLVM IR"]
  ll --> opt["LLVM IR 优化"]
  opt --> isel["指令选择"]
  isel --> alloc["寄存器分配"]
  alloc --> asm["hello.s，汇编"]
  asm --> mc["汇编器"]
  mc --> obj["hello.o，ELF relocatable"]
  obj --> lld["LLD 或系统链接器"]
  lld --> exe["hello，ELF executable"]
```

`clang` 是一个驱动程序。它会根据参数调用预处理器、前端、LLVM 优化和后端，再调用汇编器与链接器。学习 LLVM 时，拆开这些步骤比直接执行一条 `clang hello.c` 更容易定位问题。

## 3. LLVM 项目目录总览

LLVM monorepo 中的顶层目录较多。下面列出初学者最常遇到的部分：

| 目录 | 作用 | 入门时关注的内容 |
|---|---|---|
| `llvm/` | LLVM 核心库、优化器、后端和工具 | IR、Pass、CodeGen、MC |
| `clang/` | C、C++、Objective-C 前端和编译驱动 | AST、Sema、CodeGen、Driver |
| `lld/` | LLVM 项目中的链接器 | Linux ELF、符号、section、relocation |
| `compiler-rt/` | 编译器运行时库 | builtins、Sanitizer、profile、人造运行时 |
| `libc/` | LLVM 的实验性 C 标准库实现 | Linux libc 运行时实现 |
| `libcxx/` | LLVM 的 C++ 标准库实现 | `std::vector`、`std::string` 等 |
| `libcxxabi/` | C++ ABI 支持 | 异常、RTTI、虚函数相关 ABI |
| `libunwind/` | 栈展开库 | 异常展开和回溯 |
| `mlir/` | 多层中间表示基础设施 | 方言、渐进 lowering、硬件加速器 |
| `polly/` | 基于多面体模型的循环优化 | 循环变换和数据局部性 |
| `llvm-project/` 根目录 | 构建和项目配置 | CMake、`runtimes`、统一构建 |

本文重点解释 `llvm/`、`clang/`、`lld/` 和 `compiler-rt/` 的协作。MLIR、Polly 和各类运行时可以在建立基础概念后继续学习。

### 3.1 MLIR 为什么要保留多个层次？

MLIR（Multi-Level Intermediate Representation，多层中间表示）是 LLVM 项目里用来构建编译器的框架。假设你要编译一个矩阵乘法。在较高层，一条 `linalg.matmul` 就表达了“两个矩阵相乘并累加到输出”。在较低层，同一计算可能表现为循环、读写内存、乘法和加法。**保留哪一层的信息，决定了一个 Pass 能直接看见什么。**

例如，为了反复利用缓存里的数据，可以把大矩阵乘法切成小块。在还看得见 `matmul` 时，编译器知道哪一维是行、哪一维是列、哪一维参与累加。等程序只剩下指针和跳转，要做同样的变换，就得重新分析循环和访存关系。

第一次读可以沿这条线走：先用加法认出操作和方言，再看只改写算术的转换，最后用[矩阵乘法实验](#方言实验一个矩阵乘法如何走到-llvm-ir)把形状、归约、缓冲区和 LLVM IR 串起来。

#### 方言是什么？先读懂一个操作名

**在 MLIR 里，方言（dialect）是一组有共同名字前缀、围绕同一类问题定义的操作及其规则。** 例如 `arith` 描述算术，`func` 描述函数。方言还可以定义专用类型和属性。MLIR 提供共同的表示方式，让不同方言的操作可以放在同一个函数里，并通过有类型的值衔接。

先读这一行。假设 `%a` 是 2，`%b` 是 3：

```mlir
%sum = arith.addi %a, %b : i32
```

| 读哪一部分 | 它告诉你什么 |
|---|---|
| `arith` | 到算术方言里查这条操作的定义 |
| `addi` | 做整数加法。它的定义规定输入和结果的类型必须相符 |
| `%a, %b : i32` | 这次加的是两个 32 位整数 |
| `%sum` | 给结果起名。这个例子中结果是 5，后续操作可以使用它 |

如果下一行写 `func.return %sum : i32`，就是让函数返回刚算出的 5。`arith.addi` 产生一个 `i32` 值，`func.return` 接收它，类型与函数声明的返回类型一致。这里已经有两个方言在协作。看到 `func.func` 时也按同一规则拆开读：点前的 `func` 是方言名，点后的 `func` 是定义函数的操作名。

```mermaid
flowchart TD
  f["func.func 声明函数，接收两个 i32 参数"] --> a["arith.addi 读取参数 2 和 3"]
  a -->|"结果 %sum，类型 i32"| r["func.return 返回 5"]
```

**方言和 Pass 各做什么？** 方言定义“这条操作是什么意思”。Pass 是分析或改写程序的一段编译器代码。优化 Pass 可以把 `arith.addi %a, %zero` 化简成已有的 `%a`；转换 Pass 可以把 `arith.addi` 改写成另一个方言的 `llvm.add`。选择哪个 Pass、何时运行，由编译流程决定。

#### 方言里的一个操作，究竟定义了什么？

读操作时可以依次看四件事。以 `%r = linalg.matmul ...` 为例：

| 要读什么 | 放到矩阵乘法里理解 |
|---|---|
| 操作数和结果 | 哪些值是 A、B 和初始 C？张量形式产生新的结果值 `%r`；缓冲区形式把结果写入 C |
| 类型 | `tensor<2x3xf32>` 表示一个有 2 行 3 列的张量值，元素为 32 位浮点数。类型约束了这次操作可以接收什么值 |
| 属性和区域 | 属性记录编译时信息，例如哪条迭代轴用于归约。区域可以容纳一段计算，例如每取到一对 A、B 元素时怎样更新累加值 |
| 语义和检查规则 | C 的旧值参加累加；A 的列数与 B 的行数必须相同。若维度在编译期已知，验证器就能检查两者是否匹配 |

这些规则使优化有据可依。比如，在张量表示中可以沿着“谁使用了这个结果值”查找可融合的后继算子。换成对缓冲区的写入后，另一个名字可能指向同一块内存，移动或合并写入还要检查是否影响其他读者。MLIR 的操作可以通过**接口**向通用 Pass 提供共同信息；例如不同的结构化线性代数操作都能提供索引关系，分块代码因而可以复用。每种操作支持哪些接口，由它的定义决定。[Linalg 接口源码](../../../llvm-project/mlir/include/mlir/Dialect/Linalg/IR/LinalgInterfaces.td)

有两个名字特别容易混。**方言**按语义组织操作，**阶段**指一条编译流程在某一时刻的整份 IR。一个阶段中经常同时出现 `func`、`arith`、`linalg`。同一个方言也可以贯穿多个阶段。另一个细节是，`tensor<…>` 这个张量类型由 MLIR 内建；`tensor.extract_slice` 才是 `tensor` 方言定义的取切片操作。读 IR 时，可以分别问“这是什么类型的值”和“谁定义了处理这个值的操作”。[MLIR 内建类型](https://mlir.llvm.org/docs/Dialects/Builtin/)

#### 怎样读一个 MLIR 函数

把下面的小函数保存为 `add.mlir`。它计算 `(a + 0) + b`，特意保留一次加零，下一步可以观察优化效果。

```mlir
func.func @add(%a: i32, %b: i32) -> i32 {
  %zero = arith.constant 0 : i32
  %x = arith.addi %a, %zero : i32
  %sum = arith.addi %x, %b : i32
  func.return %sum : i32
}
```

从 `func.return` 往回读：函数返回 `%sum`，它来自 `%x` 和 `%b` 的加法，而 `%x` 等于 `%a + 0`。读这一段只需认识四个词：

| 概念 | 在例子里怎么看 |
|---|---|
| 操作（operation） | `arith.addi` 描述一次整数加法。`func.func` 本身也是操作，它可以容纳整个函数体 |
| 方言（dialect） | `arith` 定义常量和算术，`func` 定义函数和返回。一段程序可以同时使用两者 |
| 值与类型 | `%sum` 是这次加法产生的 SSA 值，在这里定义一次，随后可以多次使用。`i32` 表示 32 位整数 |
| 区域与块（region、block） | 函数体是一个区域，内部按块组织操作。这个直线函数只有一个入口块，最后一条操作返回结果 |

**Lowering（逐步降低抽象层次）**指把一种表示改写成更接近执行方式的表示。下面用 CPU 举例；每个编译器可以选择自己的方言和转换顺序。

```mermaid
flowchart TD
  mat["MLIR · linalg.matmul 表达矩阵乘法"] --> tile["在矩阵层分块"]
  tile --> loop["用循环、访存和算术表达各个小块"]
  loop --> dialect["MLIR 的 LLVM 方言"]
  dialect -->|翻译| ir["LLVM IR"]
  c["常规 C 程序"] --> clang["Clang"] --> ir
  ir --> backend["LLVM 优化器与目标后端"]
  backend --> cpu["x86 或 RISC-V 机器指令"]
```

图里的 **LLVM 方言**仍然遵守 MLIR 的表示规则，例如整数加法写作 `llvm.add`。完成相应的方言转换后，`mlir-translate --mlir-to-llvmir` 可以导出 LLVM IR，随后就能接上前面学过的 `opt` 和 `llc`。看实际代码时，`mlir/lib/Dialect/` 放各方言的实现，`mlir/lib/Conversion/` 放转换规则。官方 Toy 教程的第 5、6 章连起来展示了从高层计算到 LLVM IR 的过程。[Toy 第 5 章](https://mlir.llvm.org/docs/Tutorials/Toy/Ch-5/) · [Toy 第 6 章](https://mlir.llvm.org/docs/Tutorials/Toy/Ch-6/)

#### 在 Linux 上观察一次优化和一次转换

使用同一版的 `mlir-opt` 和 `mlir-translate`，在 `add.mlir` 所在目录执行以下命令。示例已用 MLIR 18.1.3 验证。

```bash
mlir-opt add.mlir --canonicalize -o simple.mlir
mlir-opt simple.mlir --pass-pipeline='builtin.module(func.func(convert-arith-to-llvm),convert-func-to-llvm)' -o lowered.mlir
mlir-translate --mlir-to-llvmir lowered.mlir -o add.ll
```

`--canonicalize` 应用规范化规则。`--pass-pipeline` 指定转换的顺序和作用范围：`builtin.module(...)` 是整个模块，`func.func(convert-arith-to-llvm)` 在每个函数内改写算术，随后 `convert-func-to-llvm` 在模块上转换函数和返回。单引号让 shell 原样传递括号。最后的 `--mlir-to-llvmir` 选择翻译方向，三条命令都用 `-o` 指定下一步读取的文件。

| 打开哪个文件 | 找哪一行 | 发生了什么 |
|---|---|---|
| `simple.mlir` | `%0 = arith.addi %arg0, %arg1 : i32` | `canonicalize` 消掉加零和用不到的常量，只剩一次加法 |
| `lowered.mlir` | `%0 = llvm.add %arg0, %arg1 : i32` | 两个转换 Pass 分别改写算术和函数。文件仍是 MLIR，操作已属于 LLVM 方言 |
| `add.ll` | `%3 = add i32 %0, %1` | 翻译得到 LLVM IR，可以交给 `opt` 或 `llc`。打印时名字可能变化，沿值的定义和使用关系就能认出同一次加法 |

**可以只转换一条加法，保留函数原来的方言吗？** 用上一步得到的 `simple.mlir` 做一个对照。运行时只启用算术转换：

```bash
mlir-opt simple.mlir --pass-pipeline='builtin.module(func.func(convert-arith-to-llvm))' -o mixed.mlir
```

`builtin.module(...)` 表示从模块开始，`func.func(...)` 表示对其中的函数运行括号里的 Pass。这里省去了转换函数的 `convert-func-to-llvm`，`-o mixed.mlir` 保存中间结果。打开它能看到：

```mlir
module {
  func.func @add(%arg0: i32, %arg1: i32) -> i32 {
    %0 = llvm.add %arg0, %arg1  : i32
    return %0 : i32
  }
}
```

函数仍是 `func.func`，加法已经是 `llvm.add`。打印器在这个函数体内把 `func.return` 简写成了 `return`。两种方言的操作在同一阶段共存。再对照上表的 `lowered.mlir`，函数才变成 `llvm.func`；执行翻译后，`add.ll` 中才出现 LLVM IR 的 `define` 和 `add i32`。

回到你的 NPU：`linalg.matmul` 已经定义了“矩阵相乘并累加”。如果设备库正好提供这个运算，可以写一条转换规则，把它变成库调用。若还要让多个 Pass 跟踪“这个部分和保存在专用片上累加器里，下一块必须接着用它”，可以在自定义 `npu` 方言里定义累加器类型和相应操作。例如 `npu.mma` 可以是你为**块矩阵乘加**取的操作名；你还要定义它接受什么块、产生什么值、如何下降到硬件。后面的 NPU 示例展示了这个累加器如何在两次乘加之间传递。

在矩阵例子里，`linalg` 表达带索引关系的线性代数，`scf` 表达结构化循环和条件，`memref` 表达可按下标访问的内存视图。看到 `memref<2x3xf32>` 时，可以先把它读成“2 行 3 列的浮点内存视图”，再去看它的步长、偏移和地址空间。详细对照见第 1.1 节。读一个新方言时，可以先选一条操作，看看它的输入、结果和它保留的计算信息。[MLIR 语言参考](https://mlir.llvm.org/docs/LangRef/)

#### 方言实验：一个矩阵乘法如何走到 LLVM IR

下面跟踪 `C + A × B`。A 为 `2×3`，B 为 `3×2`，C 为 `2×2`。整个函数的数学含义保持一致；每一步让一种实现细节变得可见。**先看步骤 1 和 2**：它们分别回答“怎样计算”和“在哪里存结果”，是 AI 编译器中两个不同的决定。

```mermaid
flowchart TD
  input["张量上的 linalg.matmul"] --> general["linalg.generic：列出索引、归约轴和元素乘加"]
  general --> buffers["缓冲化：决定用哪个缓冲区保存结果"]
  buffers --> loops["scf + memref + arith：循环、读写、乘加"]
  loops --> low["LLVM 方言：地址计算、分支和标量指令"]
  low --> ir["LLVM IR：交给 opt 或目标后端"]
  input -.->|形状与精度适合时的另一条路径| tile["为 NPU 分块，调用矩阵指令或设备库"]
```

**起点。** 在本手册所在目录运行实验。输入文件是一个可以直接交给 MLIR 18.1.3 的函数，其中 `outs(%c …)` 提供累加初值，`%r` 是结果张量。[打开 dialect_matmul.mlir](./demos/dialect_matmul.mlir)

```mlir
func.func @mm_tensor(%a: tensor<2x3xf32>, %b: tensor<3x2xf32>,
                     %c: tensor<2x2xf32>) -> tensor<2x2xf32> {
  %r = linalg.matmul ins(%a, %b : tensor<2x3xf32>, tensor<3x2xf32>)
                     outs(%c : tensor<2x2xf32>) -> tensor<2x2xf32>
  return %r : tensor<2x2xf32>
}
```

**1．展开矩阵乘法的定义。**

```bash
mlir-opt demos/dialect_matmul.mlir --linalg-generalize-named-ops -o generic.mlir
```

`--linalg-generalize-named-ops` 把命名操作改写成更通用的 `linalg.generic`；本实验各步的 `-o` 都把结果写入指定文件。打开 `generic.mlir`，把 `d0,d1,d2` 依次读作行 `i`、列 `j`、归约下标 `k`：

```text
(d0,d1,d2) -> (d0,d2)     读 A[i,k]
(d0,d1,d2) -> (d2,d1)     读 B[k,j]
(d0,d1,d2) -> (d0,d1)     更新 C[i,j]
iterator_types = ["parallel", "parallel", "reduction"]
```

对一个固定的 `(i,j)`，不同的 `k` 都更新同一个输出元素，这就是**归约**。操作区域中的 `arith.mulf`、`arith.addf` 和 `linalg.yield` 依次计算乘积、加到部分和、交回更新值。此刻没有生成三个循环，却已经知道哪些输出块可以独立处理。优化器还可以依靠这些信息选择分块和融合方式。

例如模型要算 `ReLU(A × B + bias)`，可以让完成一个输出块的代码就地加偏置、做 ReLU，省掉中间结果的一次写回和读回。为什么要等该块沿 K 累加完？假设某个输出的两个部分积依次是 −3、4，偏置为 0，正确结果是 `ReLU(−3 + 4) = 1`。若先对第一个部分和做 ReLU，就会算成 4。将偏置加到每一个 K 块也会重复计入。这个融合机会和它的限制，都来自操作语义。

**2．把张量值映射到缓冲区。**

```bash
mlir-opt generic.mlir --one-shot-bufferize="bufferize-function-boundaries" -o buffers.mlir
```

`--one-shot-bufferize` 分析哪些张量值可以共用存储，参数 `bufferize-function-boundaries` 把函数参数和返回类型也纳入转换。打开 `buffers.mlir`，仍然能找到同一组索引和乘加。变化在输入输出：参数变成了 `memref`，输出写入 `outs(%arg2 …)`，函数最后 `return %arg2`。本例复用了 C 的缓冲区；若复用会覆盖其他使用者还要读取的值，转换可能需要额外分配或复制。类型里的 `strided<[?, ?], offset: ?>` 表明步长和偏移由运行时描述符提供。[上游缓冲化说明](../../../llvm-project/mlir/docs/Bufferization.md)

**3．把计算顺序和访存写出来。**

```bash
mlir-opt buffers.mlir --convert-linalg-to-loops -o loops.mlir
```

`--convert-linalg-to-loops` 将缓冲区上的结构化运算展开。打开 `loops.mlir`，原来的三个轴成了三层 `scf.for`，原来的三个索引映射成了 `memref.load` 和 `memref.store` 的下标。乘法和加法仍用 `arith` 表达。后面的矩阵例子列出了循环体，可以逐行对照。

**4．生成 LLVM 方言，再翻译为 LLVM IR。**

```bash
mlir-opt loops.mlir --expand-strided-metadata --lower-affine \
  --convert-scf-to-cf --convert-arith-to-llvm --finalize-memref-to-llvm \
  --convert-func-to-llvm --convert-cf-to-llvm --reconcile-unrealized-casts -o llvm.mlir
mlir-translate llvm.mlir --mlir-to-llvmir -o mm.ll
opt -passes=verify -disable-output mm.ll
```

| 选项 | 在这条命令里负责什么 |
|---|---|
| `--expand-strided-metadata`、`--lower-affine` | 为需要展开的步长/偏移元数据和仿射索引准备低层表示；输入中相应操作已经消失时，该步可以没有可见变化 |
| `--convert-scf-to-cf`、`--convert-cf-to-llvm` | 前者把结构化循环转换成基本块和跳转；后者再把这些跳转转成 LLVM 方言操作 |
| `--convert-arith-to-llvm`、`--finalize-memref-to-llvm`、`--convert-func-to-llvm` | 分别处理算术、缓冲区描述符与访存、函数边界。在 `llvm.mlir` 里能找到 `llvm.fmul`、`llvm.getelementptr` 和 `llvm.func` |
| `--reconcile-unrealized-casts` | 清理逐步转换期间能够相互抵消的临时类型转换 |
| `--mlir-to-llvmir` | 翻译已降好的模块。打开 `mm.ll`，实际乘加是 `%85 = fmul float %64, %74`、`%86 = fadd float %84, %85`。此时使用 LLVM IR 语法 |
| `-passes=verify -disable-output` | 让 LLVM 的 `opt` 验证最终 IR 并省略正常输出。上述输入在 LLVM 18.1.3 下验证通过 |

**形状写错时，谁会发现？** 复制输入文件，把 B 的两处 `tensor<3x2xf32>` 都改为 `tensor<4x2xf32>`，再交给 `mlir-opt`。仅解析并验证输入就会报错，诊断含有 `dimension #0 to be 3, but found 4`。B 的第 0 维必须等于 A 的第 1 维；错误出在矩阵乘法的规则，与最终用 CPU 还是 NPU 执行无关。

**换成自研芯片时，编译器要做哪一个决定？** 上述命令选择了通用循环路径。若要走矩阵单元，可以趁 `linalg.matmul` 或等价的索引和归约结构还在时匹配它。举例说，形状能分成支持的块、累加精度符合要求、数据布局可用时，把计算块改写为目标操作；其余情况保留给通用路径。在 MLIR 的方言转换框架里，开发者可以用 `ConversionTarget` 声明这一步允许留下哪些操作，用转换规则描述怎样替换，类型也变动时用 `TypeConverter` 处理对应关系。规则匹配失败后能否保留原操作，取决于本阶段的合法性设置。目标被声明为必须转换的操作若仍然存在，转换会失败。[方言转换框架](../../../llvm-project/mlir/docs/DialectConversion.md)

#### LLVM IR 的表达边界与 MLIR 方言的选择

**“能表达”可以问两件事：能不能算出这个结果？能不能要求硬件按指定方式完成它？** 四路整数加法的结果可以用 `add <4 x i32>` 精确表达。一个目标可以选一条向量指令，另一个目标可以用四条标量指令。两种实现都满足这条 IR 的语义。换成下面两个例子，答案就不同了。

**例一：矩阵乘法可以用 LLVM IR 计算，但展开成循环后，矩阵结构就不再一眼可见。** 把下面的内容保存为 `mm.mlir`。A 有 2 行 3 列，B 有 3 行 2 列，C 有 2 行 2 列。这里的 `linalg.matmul` 计算 **C ← C + A × B**，所以要得到普通矩阵乘积，调用方应先把 C 清零。例如 A 的第一行为 `[1, 2, 3]`、B 的第一列为 `[4, 5, 6]`，初始 C 为零时，C 的左上角得到 `1×4 + 2×5 + 3×6 = 32`。

```mlir
func.func @mm(%a: memref<2x3xf32>, %b: memref<3x2xf32>,
              %c: memref<2x2xf32>) {
  linalg.matmul ins(%a, %b : memref<2x3xf32>, memref<3x2xf32>)
                outs(%c : memref<2x2xf32>)
  return
}
```

```bash
mlir-opt mm.mlir --convert-linalg-to-loops -o mm.loops.mlir
```

`mlir-opt` 读取输入模块，`--convert-linalg-to-loops` 把缓冲区上的线性代数操作展开成循环，`-o` 指定输出文件。打开 `mm.loops.mlir`，能看到三层 `scf.for`：外两层遍历 C 的行和列，内层遍历长度为 3 的归约维。循环体从 A、B 和 C 读取元素，用 `arith.mulf`、`arith.addf` 计算并写回 C。**这一站仍然是 MLIR**，还可以继续下降到 LLVM IR。

本机 MLIR 18.1.3 输出的循环体如下。顺着三个下标找，读取位置依次是 A[i,k]、B[k,j]、C[i,j]，写回位置仍是 C[i,j]。

```mlir
    scf.for %arg3 = %c0 to %c2 step %c1 {
      scf.for %arg4 = %c0 to %c2 step %c1 {
        scf.for %arg5 = %c0 to %c3 step %c1 {
          %0 = memref.load %arg0[%arg3, %arg5] : memref<2x3xf32>
          %1 = memref.load %arg1[%arg5, %arg4] : memref<3x2xf32>
          %2 = memref.load %arg2[%arg3, %arg4] : memref<2x2xf32>
          %3 = arith.mulf %0, %1 : f32
          %4 = arith.addf %2, %3 : f32
          memref.store %4, %arg2[%arg3, %arg4] : memref<2x2xf32>
        }
      }
    }
```

如果你想让 NPU 的矩阵单元一次吃一块数据，在 `linalg.matmul` 还在时就知道哪两个维度决定输出、哪个维度要累加。若先展开成通用的加载、乘加和跳转，就得再从循环中识别这些关系。LLVM 本身也有 `llvm.matrix.multiply` intrinsic，可显式保留特定矩阵乘法的语义；选择在哪一层做分块，取决于那一层还能看到哪些信息。[LLVM intrinsic 定义](../../../llvm-project/llvm/include/llvm/IR/Intrinsics.td)

**例二：普通 LLVM IR 指令无法直接要求一台特定的 NPU 启动 DMA，并返回这笔传输的完成凭据。** 设想你的 NPU 要求下面的时序。这里的名字是硬件接口示意。

```text
t = dma_start(DDR 中的 A, SRAM 中的 B, 4096 字节)
compute(C)       // 只处理另一块独立数据，可以与搬运重叠
dma_wait(t)      // 等待这一笔传输完成，保证结果对后续读取可见
compute(B)
```

下面两条分支可以重叠。读取 B 之前，需要等 DMA 完成。

```mermaid
flowchart TD
  submit["提交 DMA 并取得 t"] --> transfer["设备将 A 搬到 B"]
  submit --> work["主程序计算独立的 C"]
  transfer --> waitop["dma_wait(t) 返回"]
  work --> waitop
  waitop --> use["读取 B 并计算"]
```

`llvm.memcpy` 能描述复制这 4096 字节的效果，但它没有“提交给指定 DMA 引擎并返回完成凭据”的接口。普通 `load`、`store` 或 `fence` 也没有定义这个设备协议。若芯片提供运行时 API，LLVM IR 可以 `call` 启动函数、保存返回的句柄，再 `call` 等待函数；若后端要直接发专用指令，可以定义目标 intrinsic 并实现 lowering。提交和等待的副作用、内存可见性都要按设备协议建模，否则优化器可能错误地移动访问。MLIR 已有 `memref.dma_start` 和 `memref.dma_wait`，用 tag 关联一次传输和等待。若能用这个约定描述硬件，只需把它们降到你的运行时或指令。[MemRef DMA 定义](../../../llvm-project/mlir/include/mlir/Dialect/MemRef/IR/MemRefOps.td)

**那么，MLIR 哪些需要自己写？** 初学时可以手写十行 `.mlir` 做实验。接入实际模型后，通常由前端或导入器根据程序自动构造操作。上面的实验直接使用上游 `func`、`linalg`、`memref` 方言和已有的转换 Pass，没有编写任何方言。

| 你的 NPU 项目需要什么 | 可以复用什么 | 你需要实现什么 |
|---|---|---|
| 模型里已有矩阵乘法、逐元素加法 | 前端已有的导入路径，以及 `linalg`、`arith` 等方言 | 若输入框架缺少对应导入规则，补上从该算子到现有操作的映射 |
| 芯片有普通四路向量加法 | MLIR 的向量运算、到 LLVM IR 的既有转换，以及 `add <4 x i32>` | 在目标后端接好向量类型、指令选择和编码。单为这条加法无需新建 MLIR 方言 |
| DMA 启动与等待能对应现有语义 | `memref.dma_start`、`memref.dma_wait` | 写针对该设备的转换，将 tag、地址空间、长度映射到实际设备接口 |
| 硬件有必须保留的特殊约束，例如矩阵单元产生一个只能被后续专用指令消费的片上累加器 | 上层的分块、循环和外围算术仍可复用 | 若现有表示会丢掉这项约束，可新增少量 `npu` 操作或类型，定义合法输入、结果和副作用，再实现到指令或运行时的转换 |

对还没有硬件的 NPU 原型，可以从这份 `mm.mlir` 开始：先跑通已有的循环下降，再让同一条 `linalg.matmul` 在满足形状和类型条件时改走模拟器的矩阵接口。这样可以直接比较两条路径算出的 C，等到需要建模专用累加器或异步队列时，再决定要加哪些方言操作。

#### NPU 有矩阵乘法指令时，一次 matmul 会变成什么？

沿用前面的 `mm.mlir`。源程序仍然写 `linalg.matmul`。变化发生在**下降时选择的实现**：编译器可以保留矩阵乘法的结构，按矩阵单元接受的大小切块，把每个合适的小块映射到硬件。即使电路支持矩阵乘法，编译器也需要知道这项能力，以及软件如何调用它。

```mermaid
flowchart TD
  mat["linalg.matmul：C 累加 A 乘 B"] --> check{"芯片支持所需类型、累加语义和数据布局？"}
  check -->|否| ref["转换为通用循环或调用其他内核"]
  check -->|是| tile["按硬件的 M、N、K 分块；决定尾块处理方法"]
  tile --> prep["把 A、B 块送到指定存储位置，准备累加器"]
  prep --> mma["发出块矩阵乘加；沿 K 更新同一个输出块"]
  mma --> store["K 处理完，写回有效的 C 元素"]
```

**先读硬件手册中一条指令的定义。** 假设教学 NPU 有一条同步的 `MMA.2x2x2`（matrix multiply-accumulate，矩阵乘加）。它读取 A 块、B 块和旧累加器，计算 `新累加器 = 旧累加器 + A块 × B块`。一般写作 `M×N×K`：输入形状分别为 `M×K` 和 `K×N`，输出为 `M×N`。若你的硬件只有覆盖写的 `D = A × B`，K 分块产生的部分积需要另行相加，还要保留源程序要求的初始 C。是否支持累加，直接决定要生成哪些指令。

**同一个例子，为什么要发两条 MMA？** 取 A 的形状为 `2×3`，B 为 `3×2`，C 初始为零。一个输出块正好覆盖整个 C，但每条指令只能沿 K 消耗两项；本例 K 为 3。将最后缺少的一列 A 和一行 B 填零，填充发生在本地块内，无需越界读取输入。

| 阶段 | 送入硬件的 A 块 | 送入硬件的 B 块 | 指令完成后的 2×2 累加器 |
|---|---|---|---|
| 初始化 | — | — | `[[0,0],[0,0]]` |
| 第 1 条 MMA，取 K 的第 0、1 项 | `[[1,2],[4,5]]` | `[[4,1],[5,2]]` | `[[14,5],[41,14]]` |
| 第 2 条 MMA，取第 2 项并填零 | `[[3,0],[6,0]]` | `[[6,3],[0,0]]` | `[[32,14],[77,32]]` |

看左上角就能追完整条数据流。第一条得到 `1×4 + 2×5 = 14`，第二条在 14 上加 `3×6 + 0×0` 得到 32。最后写回 C。若算子要求 `C += A×B` 且 C 已有值，第一条的累加器应从原来的 C 读取；若是 `torch.matmul(A, B)`，累加器从零开始。本例的数据都能精确表示。真实浮点模型还要检查输入精度、累加精度、舍入与融合乘加是否满足源程序的数值要求。

在本手册所在目录执行下列命令。`python3` 后面是脚本路径，无需额外依赖。脚本分别执行通用计算和两次块乘加，逐步打印输入块及累加器，并比较结果。[打开演示脚本](./demos/npu_mma_tiles.py)

```bash
python3 demos/npu_mma_tiles.py
```

```text
K 从 0 开始：A块=[[1, 2], [4, 5]] B块=[[4, 1], [5, 2]] 累加器=[[14, 5], [41, 14]]
K 从 2 开始：A块=[[3, 0], [6, 0]] B块=[[6, 3], [0, 0]] 累加器=[[32, 14], [77, 32]]
通用循环=[[32, 14], [77, 32]]，两条路径一致
```

**编译器具体改哪里，取决于芯片怎样接受工作。**

| 芯片给软件的接口 | 从矩阵 IR 到硬件的路径 | 你要实现的部分 |
|---|---|---|
| 有设备 ISA，矩阵指令读取规定的寄存器块或片上缓冲区 | `linalg.matmul → 分块 → 块级矩阵乘加 → 设备 MMA 指令` | 在 MLIR 中匹配形状、类型和布局，安排搬运、累加和尾块。若用 LLVM 生成设备代码，把块级运算降到目标 intrinsic 或已有目标节点，在目标后端定义操作数、约束和编码 |
| 由主机提交 GEMM 描述符或调用厂商算子库 | `linalg.matmul → 运行时调用 → 驱动提交 → NPU 执行` | 生成调用及参数，包括地址、形状、步长和初始 C 的语义。若库已负责分块，编译器可一次提交整个矩阵；CPU 的 LLVM 后端只需按 ABI 生成这个调用 |

可先在 `linalg.matmul` 这一层写有条件的转换，放在通用的 `--convert-linalg-to-loops` 之前。部分 K 块可选择硬件掩码、合法填充或尾部循环；部分 M、N 块还要限制写回范围。输入很小时，打包、搬运或启动的开销可能超过硬件收益，可以继续走通用路径。若从 Triton 进入，同样的匹配也可以从保留点积语义的 `tt.dot` 出发。上游有一个可读的 GPU 类比，`nvgpu.mma.sync` 明确记录块形状和寄存器片段，文档在操作定义里给出了从 `vector.contract` 到 NVVM 的位置。[上游矩阵乘加操作定义](../../../llvm-project/mlir/include/mlir/Dialect/NVGPU/IR/NVGPUOps.td)

示例验证的是块的划分、尾块补零和累加结果。`MMA.2x2x2` 是教学用的假想指令，运行脚本使用的是 CPU 上的数值模型。

**关于 Genesis。** 当前仓库的 LLVM 和 MLIR 入门文档里没有查到名为 Genesis 的标准编译阶段。同名项目需要结合出处识别。例如，`Genesis-Embodied-AI/Genesis` 是机器人与具身 AI 使用的物理仿真平台，可以模拟物体运动和接触。如果原文谈的是这个项目，就应从仿真场景和物理求解器理解它；具体是否使用 MLIR，需要看对应版本的实现。[Genesis 项目](https://github.com/Genesis-Embodied-AI/Genesis)

### 3.2 Triton 怎样用 MLIR 和 LLVM 编译 GPU 程序？

Triton 是一个独立的开源项目，提供用 Python 语法编写 GPU 核函数（kernel）的语言和编译器。核函数是一段交给 GPU 并行执行的代码。在 Triton 里，程序员通常描述**一个程序实例处理一块数据时做什么**，编译器再决定这块数据里的元素怎样分给线程。MLIR 为 Triton 提供定义方言和编写 Pass 的框架；LLVM 则提供更低层的优化和目标代码生成能力。[Triton 项目](https://github.com/triton-lang/triton)

#### 一个实例处理哪几个元素？

假设要计算两个数组的逐元素和 `z[i] = x[i] + y[i]`。以下核函数的输入是三个数组的设备指针、元素总数 `n` 和编译期块大小 `BLOCK`。

```python
import triton
import triton.language as tl

@triton.jit
def add_kernel(x, y, z, n, BLOCK: tl.constexpr):
    idx = tl.program_id(0) * BLOCK + tl.arange(0, BLOCK)
    valid = idx < n
    a = tl.load(x + idx, mask=valid, other=0.0)
    b = tl.load(y + idx, mask=valid, other=0.0)
    tl.store(z + idx, a + b, mask=valid)
```

用 `n = 10`、`BLOCK = 4` 手算，需要启动三个程序实例。编号 0 负责下标 0–3，编号 1 负责 4–7，编号 2 算出 8、9、10、11。最后一个实例只有前两个位置的 `valid` 为真，所以它只读写下标 8 和 9。`BLOCK` 数的是每个实例处理的**元素数**；实际线程数和每个线程持有几个元素由编译配置及数据布局决定。[官方向量加法教程](https://triton-lang.org/main/getting-started/tutorials/01-vector-add.html)

#### 同一次加法，在编译途中变成什么？

对照第 3.1 节，TTIR 和 TTGIR 是 Triton 命名的阶段产物。TTIR 中可以同时读到 Triton 方言的 `tt.load` 和算术方言的 `arith.addf`；TTGIR 中还可看到描述张量在线程间如何分布的布局属性。Triton 自己选择这些转换，并在 NVIDIA 路径上接入 LLVM；上一节的 Linalg 循环实验展示的是另一条编译流程。[本地 Triton 阶段入口](../../../triton/third_party/nvidia/backend/compiler.py)

下面画的是 Linux 上 NVIDIA GPU 的典型路径。图中间的 TTIR 和 TTGIR 都是 MLIR，名字表示 Triton 编译器不同阶段的中间产物。

```mermaid
flowchart TD
  src["Triton 核函数：按块读取、相加、写回"] --> ttir["TTIR：保留一块元素及其掩码"]
  ttir --> ttgir["TTGIR：为这块数据选择 GPU 布局"]
  ttgir --> low["MLIR 的 LLVM 方言及目标相关操作"]
  low --> llir["翻译成 LLVM IR"]
  llir --> ptx["LLVM NVPTX 后端生成 PTX"]
  ptx --> bin["NVIDIA ptxas 汇编成 cubin"]
  bin --> run["驱动加载，GPU 执行"]
```

- **看 TTIR 时，问“这一块算什么？”** 示例中仍能认出带掩码的 `tt.load`、张量加法和 `tt.store`。Triton 在 MLIR 上定义了这些面向 GPU 编程的操作，也复用了 `arith` 等现有方言。
- **看 TTGIR 时，问“哪些线程拿哪些元素？”** 这一层为张量赋予布局。给相邻线程安排相邻地址，是编译器改善访存合并的一种方式。布局改变的是这块数据的分工，数组相加的含义保持一致。
- **看 LLVM IR 和 PTX 时，问“为哪种硬件生成什么代码？”** LLVM 的 NVPTX 后端输出 PTX，即 NVIDIA 的虚拟指令集汇编。随后 `ptxas` 针对具体 GPU 生成包含机器码的 cubin。换成 AMD GPU 时，低层代码生成走 LLVM 的 AMDGPU 后端，输出 AMD GPU 代码对象。[NVIDIA 后端源码](https://github.com/triton-lang/triton/blob/main/third_party/nvidia/backend/compiler.py) · [AMD 后端源码](https://github.com/triton-lang/triton/blob/main/third_party/amd/backend/compiler.py)

如果在支持 Triton 的 NVIDIA GPU 上装好了 PyTorch，可把下面的代码接在核函数后运行。它先检查结果，再打印同一次编译的中间产物。先对照 TTIR 和 TTGIR 中的同一条读取操作，观察张量类型上多出的布局信息。

```python
import torch

x = torch.arange(10, device="cuda", dtype=torch.float32)
y = torch.ones_like(x)
z = torch.empty_like(x)
kernel = add_kernel[(triton.cdiv(x.numel(), 4),)](x, y, z, x.numel(), BLOCK=4)
torch.testing.assert_close(z, x + y)
for stage in ("ttir", "ttgir", "llir", "ptx"):
    print(stage, kernel.asm[stage])
```

这段代码的预期结果可以按行核对。`device="cuda"` 把 `x` 放到 GPU，`dtype=torch.float32` 指定单精度；`x` 是 0 到 9，`y` 全为 1，`empty_like` 只分配同形状的输出空间。`cdiv(10, 4)` 向上取整得到 3，`[(3,)]` 启动一维网格中的三个实例。`mask=valid` 限定有效元素，越界的加载用 `other=0.0` 填充。写回后 `z` 应为 1 到 10，`assert_close` 成功时无输出。最后的循环依次打印 TTIR 中的 `tt.load`、TTGIR 中带布局的张量、LLVM IR 的函数体和 PTX 的指令文本。

## 4. LLVM 核心库中的主要模块

### 4.1 `llvm/include/llvm/ADT`

ADT 是 LLVM 的基础数据结构库。常见类型包括：

| 类型 | 适合初学者的理解 |
|---|---|
| `ArrayRef<T>` | 只读数组视图，不拥有元素 |
| `StringRef` | 不拥有字符数据的字符串视图 |
| `SmallVector<T, N>` | 小规模数据优先放在栈上的动态数组 |
| `DenseMap` | 面向 LLVM 使用场景优化的哈希表 |
| `SetVector` | 集合语义和稳定遍历顺序的组合 |
| `ilist` | 适合 IR 节点和指令链表的侵入式列表 |

阅读 LLVM 源码时，`ArrayRef` 和 `StringRef` 让函数可以高效接收一段数据。它们本身通常不负责释放底层对象。

### 4.2 `llvm/include/llvm/Support`

Support 提供跨平台基础设施和 LLVM 常用工具类：

- 命令行参数解析
- 文件和内存映射
- 错误处理
- 路径、主机和目标信息
- YAML、JSON、原始二进制读写
- 调试输出和统计信息
- 多线程和进程辅助功能

常见类包括 `raw_ostream`、`MemoryBuffer`、`FileSystem`、`Error` 和 `Expected<T>`。

### 4.3 `llvm/include/llvm/IR`

IR 模块定义 LLVM 的核心中间表示。它包含：

- `Module`，一个编译单元
- `Function`，一个函数
- `BasicBlock`，一个基本块
- `Instruction`，一条 IR 指令
- `Value`，可被其他指令使用的值
- `Type`，值的类型
- `Use` 和 `User`，值之间的使用关系
- `Attribute` 和 `Metadata`，额外语义信息

LLVM IR 使用 SSA 形式。一个普通值在其定义后通常只有一次赋值，多个控制流路径会通过 `phi` 合并值。

```llvm
define i32 @add(i32 %a, i32 %b) {
entry:
  %sum = add i32 %a, %b
  ret i32 %sum
}
```

可以这样理解上面的对象关系：

```mermaid
classDiagram
  Module "1" o-- "many" Function
  Function "1" o-- "many" BasicBlock
  BasicBlock "1" o-- "many" Instruction
  Instruction ..> Value : 使用
  Value --> Type : 拥有类型
  class Module
  class Function
  class BasicBlock
  class Instruction
  class Value
  class Type
```

### 4.4 `llvm/lib/IR`

这里实现 IR 对象和 IR 基础操作。常见功能有：

- 创建、删除和遍历 IR 节点
- 维护基本块和指令之间的关系
- 维护 use-def 链
- 解析和打印 LLVM IR 的基础对象
- 管理属性、metadata、调试信息

`llvm/include/llvm/IR` 更像接口和数据结构声明，`llvm/lib/IR` 放置主要实现。

### 4.5 `llvm/include/llvm/IRReader` 和 Bitcode

LLVM 支持两种常见 IR 文件形式：

| 形式 | 扩展名 | 特点 |
|---|---|---|
| 文本 IR | `.ll` | 便于阅读、调试和手写 |
| Bitcode | `.bc` | 二进制形式，适合存储和传递 |

相关工具如下：

```bash
llvm-as hello.ll -o hello.bc
llvm-dis hello.bc -o hello-roundtrip.ll
printf 'define i32 @seven() { ret i32 7 }\n' > seven.ll
llvm-as seven.ll -o seven.bc
llvm-link hello.bc seven.bc -o merged.bc
llvm-dis merged.bc -o -
```

`llvm-as` 把文本 IR 汇编成 bitcode，`llvm-dis` 把 bitcode 反汇编成文本 IR，`llvm-link` 合并多个 LLVM 模块。

从第 2 节的 `hello.ll` 开始。第一条生成二进制 `hello.bc`；第二条的 `hello-roundtrip.ll` 又能读到 `define … @add` 和 `@main`。`printf` 把新函数写进 `seven.ll`，`>` 指定接收文本的文件；下一条生成 `seven.bc`。`llvm-link` 的两个位置参数就是要合并的模块。最后 `-o -` 把文本送到终端，可以在同一模块内找到 `@add`、`@main` 和返回 7 的 `@seven`。

### 4.6 `llvm/lib/Analysis`

Analysis 模块为优化 Pass 提供信息。它通常分析程序，保存结果，并供其他 Pass 查询。

常见分析包括：

- 支配树和后支配树
- 循环信息
- 别名分析
- Scalar Evolution
- Target Transform Info
- Block Frequency 和 Branch Probability
- MemorySSA
- Lazy Value Information

分析本身通常不直接修改 IR。优化 Pass 依据分析结果决定是否改写 IR。

```mermaid
flowchart LR
  ir["LLVM IR"] --> analysis["Analysis"]
  analysis --> result["支配树、循环、别名、成本模型"]
  result --> pass["Transformation Pass"]
  pass --> newir["修改后的 LLVM IR"]
```

### 4.7 `llvm/lib/Transforms`

Transforms 包含作用于 LLVM IR 的变换 Pass。常见目录包括：

| 目录 | 典型工作 |
|---|---|
| `InstCombine` | 合并和简化单条或相邻 IR 指令 |
| `Scalar` | 标量优化，例如 GVN、SROA、EarlyCSE |
| `Utils` | 公共变换辅助功能 |
| `IPO` | 跨函数优化，例如内联和死函数删除 |
| `Vectorize` | 循环向量化和 SLP 向量化 |
| `Scalar`、`Utils` 中的循环相关文件 | 循环简化、展开、旋转和分割 |
| `AggressiveInstCombine` | 更激进的指令组合 |
| `Instrumentation` | 插桩和性能分析相关变换 |
| `Coroutines` | 协程 lowering |
| `CFGuard` 等 | 目标或安全相关的 IR 变换 |

可以用 `opt` 运行指定 Pass：

```bash
opt -passes=mem2reg hello.ll -S -o mem2reg.ll
opt -passes=instcombine mem2reg.ll -S -o combined.ll
opt -passes='default<O2>' hello.ll -S -o optimized.ll
```

沿用第 2 节的 `hello.ll`。这里 `opt -S` 输出文本 IR，`-passes=` 选择变换，`-o` 给结果命名。第一步提升局部栈槽，`mem2reg.ll` 的 `add` 函数直接对两个参数做加法。第二步从该结果继续化简；这条加法已经很简单，仍能在 `combined.ll` 找到它。第三条从原始 IR 独立运行整套 O2 管线。原文件来自 `clang -O0`，本次实验的函数仍带 `noinline`。`optimized.ll` 的 `add` 已经去掉栈槽，`main` 中还能看到 `tail call i32 @add`。这也解释了它和第 2 节直接用 `clang -O2` 得到的结果为什么不同。

### 4.8 `llvm/lib/Passes` 和 PassManager

PassManager 负责组织 Pass 的执行顺序、分析结果缓存和失效管理。

一个 Pass 可以是：

| 类型 | 处理对象 |
|---|---|
| Module Pass | 整个模块 |
| CGSCC Pass | 调用图中的强连通分量 |
| Function Pass | 单个函数 |
| Loop Pass | 单个循环 |
| Machine Function Pass | 后端机器函数 |

```mermaid
flowchart TD
  module["Module Pass"] --> cgscc["CGSCC Pass"]
  cgscc --> function["Function Pass"]
  function --> loop["Loop Pass"]
  function --> machine["Machine Function Pass"]
```

`-passes='default<O2>'` 表示使用 LLVM 预定义的 O2 优化管线。具体 Pass 顺序会随 LLVM 版本和目标变化。

### 4.9 `llvm/lib/CodeGen`

CodeGen 负责把优化后的 LLVM IR 变成目标相关的机器指令。主要阶段包括：

1. 指令选择
2. 类型和操作合法化
3. Machine IR 优化
4. 指令调度
5. 寄存器分配
6. 栈帧处理
7. 伪指令展开
8. 汇编或目标文件输出

```mermaid
flowchart LR
  ir["LLVM IR"] --> legalize["Legalize"]
  legalize --> isel["Instruction Selection"]
  isel --> mi["Machine IR"]
  mi --> preopt["Machine IR 优化"]
  preopt --> sched["Instruction Scheduling"]
  sched --> regalloc["Register Allocation"]
  regalloc --> frame["Frame Lowering"]
  frame --> expand["Expand Pseudo"]
  expand --> emit["AsmPrinter / MC"]
```

### 4.10 `llvm/lib/Target`

`Target` 保存不同 CPU 架构的目标后端。常见目录包括：

```text
llvm/lib/Target/X86/
llvm/lib/Target/AArch64/
llvm/lib/Target/RISCV/
llvm/lib/Target/AMDGPU/
llvm/lib/Target/ARM/
```

一个目标后端通常包含：

- 寄存器和寄存器类
- 指令和操作数定义
- 指令选择
- 调用约定
- 栈帧和序言尾声
- 调度模型
- 子目标特性
- 汇编输出
- 目标特有的优化

`llvm/lib/CodeGen` 提供通用后端框架，`llvm/lib/Target/RISCV` 等目录提供具体 CPU 的规则。

### 4.11 `llvm/lib/MC`

MC 是 Machine Code 的缩写。它处理靠近汇编和机器编码的工作：

- `MCInst`，低层机器指令表示
- 汇编文本打印
- 汇编文本解析
- 指令编码和解码
- fixup
- 目标文件写出
- 反汇编

```mermaid
flowchart LR
  mi["MachineInstr"] --> asmprinter["AsmPrinter"]
  asmprinter --> mcinst["MCInst"]
  mcinst --> encoder["MCCodeEmitter"]
  encoder --> bytes["机器字节"]
  text["汇编文本"] --> parser["AsmParser"]
  parser --> mcinst
  bytes --> disasm["Disassembler"]
  disasm --> text
```

### 4.12 `llvm/lib/Object`

Object 模块提供 ELF、Mach-O、COFF 等目标文件格式的通用读取接口。Linux 学习时重点关注 ELF：

- ELF header
- section header
- program header
- symbol table
- string table
- relocation
- DWARF 和构建属性相关数据

常用工具是 `llvm-readobj`、`llvm-objdump` 和 `llvm-nm`。

### 4.13 `llvm/lib/ExecutionEngine`

ExecutionEngine 提供执行 LLVM IR 或 JIT 生成机器代码的基础设施。常见方向包括：

| 组件 | 作用 |
|---|---|
| MCJIT | 基于 MC 层的传统 JIT |
| ORC JIT | LLVM 当前重点发展的 JIT 框架 |
| RuntimeDyld | JIT 场景下的动态重定位 |
| JITLink | 更现代的 JIT 链接基础设施 |
| lli | 执行 LLVM bitcode 的命令行工具 |

JIT 的典型流程是把内存中的 LLVM IR 编译成机器码，再解析符号并执行入口函数。

### 4.14 `llvm/utils/TableGen`

TableGen 用声明式 `.td` 文件生成大量 LLVM 代码。目标后端经常用它描述：

- 寄存器
- 指令
- 操作数
- 编码
- 汇编语法
- 调度模型
- 调用约定

```mermaid
flowchart LR
  td[".td 声明文件"] --> tblgen["llvm-tblgen"]
  tblgen --> opcode["opcode 和描述"]
  tblgen --> encoder["编码器和解码器表"]
  tblgen --> asm["汇编器匹配表"]
  tblgen --> reg["寄存器信息"]
  tblgen --> sched["调度模型"]
```

TableGen 是生成器。真正的运行逻辑仍然可能位于目标后端 C++ 文件中。

## 5. Clang 做什么

Clang 是 LLVM 生态中的 C、C++ 和 Objective-C 前端。它完成从源代码到 LLVM IR 的前半段工作，也负责编译器驱动、诊断和大量开发工具。

### 5.1 Clang 的主要模块

| Clang 目录 | 职责 |
|---|---|
| `clang/lib/Basic` | 语言选项、目标信息、诊断基础设施 |
| `clang/lib/Lex` | 词法分析和预处理器 |
| `clang/lib/Parse` | 把 token 组织成语法结构 |
| `clang/lib/Sema` | 类型检查、名称查找、重载和语言语义 |
| `clang/lib/AST` | 抽象语法树数据结构 |
| `clang/lib/Analysis` | 静态分析和 CFG 等分析 |
| `clang/lib/CodeGen` | AST 到 LLVM IR |
| `clang/lib/Driver` | 解析命令行并组织编译阶段 |
| `clang/lib/Frontend` | 编译实例、Action 和前端流程 |
| `clang/lib/Tooling` | LibTooling、AST Matcher 和源码工具 |
| `clang/lib/Serialization` | AST 文件和模块缓存 |
| `clang/lib/StaticAnalyzer` | Clang 静态分析器 |

### 5.2 Clang 前端流程

```mermaid
flowchart TD
  source["C/C++ 源文件"] --> lexer["Lexer / Preprocessor"]
  lexer --> parser["Parser"]
  parser --> ast["AST"]
  ast --> sema["Sema 语义分析"]
  sema --> codegen["Clang CodeGen"]
  codegen --> ir["LLVM IR"]
```

示例代码：

```c
int square(int x) {
  return x * x;
}
```

Clang 会先把字符转换成 token，再构建函数声明、参数和乘法表达式对应的 AST。Sema 检查 `x * x` 是否符合 C/C++ 类型规则，CodeGen 再把它转换为 LLVM IR。

以 `square(3)` 为例，源码中的两个 `x` 都引用同一个参数。AST 里可以找 `BinaryOperator` 的 `'*'`，优化后的 IR 里可以找 `mul nsw i32`，代入 3 得到 9。

### 5.3 Clang Driver 和 Frontend 的区别

`clang` 命令行程序属于 Driver。Driver 根据输入文件、目标 triple、优化级别和选项构造多个子命令。

`clang -cc1` 是更接近前端内部的接口。它适合调试前端阶段，普通使用场景推荐调用 `clang` Driver。

```bash
clang -### hello.c -O2 -o hello
```

`-###` 会打印 Driver 准备执行的命令，但不会真正执行它。这个命令能帮助你看见前端、汇编器和链接器之间的协作。

在标准错误中找带 `"-cc1"`、`"-emit-obj"` 的前端命令和末尾带 `"-o" "hello"` 的链接命令。`-O2` 选择优化级别，`-o hello` 指定计划生成的文件名。使用集成汇编器时，汇编可以在生成目标文件的同一个命令里完成。

想从头实现一个小语言前端，可以跟着 Kaleidoscope 教程写词法分析、语法分析和 IR 生成。[用 LLVM 开发新语言](https://llvm-tutorial-cn.readthedocs.io/en/latest/index.html#) · [Kaleidoscope 前端中文解读](https://zhuanlan.zhihu.com/p/430545662)

## 6. LLVM IR 是模块之间的共同语言

不同语言前端都可以生成 LLVM IR。只要 IR 语义符合 LLVM 规范，后续优化器和后端就能复用。

```mermaid
flowchart LR
  c["C / C++"] --> clang["Clang"]
  rust["Rust"] --> rustc["Rust 前端"]
  swift["Swift"] --> swiftc["Swift 前端"]
  other["其他语言"] --> frontend["其他 LLVM 前端"]
  clang --> ir["LLVM IR"]
  rustc --> ir
  swiftc --> ir
  frontend --> ir
  ir --> optimizer["共同的优化框架"]
  optimizer --> backends["共同的目标后端"]
```

### 6.1 LLVM IR 的核心概念

#### Module

`Module` 通常对应一个输入文件或一个链接单元。它包含函数、全局变量、别名、目标 triple 和数据布局。

#### Function

`Function` 包含函数类型、参数、基本块、属性和调用约定。

#### BasicBlock

基本块是一段只有一个入口、末尾只有一个控制流转移的指令序列。末尾指令通常是 `br`、`switch` 或 `ret`。

#### Instruction

指令产生值或产生副作用。`add` 产生整数值，`store` 写入内存，`call` 调用函数。

#### SSA

SSA 要求一个值在程序中有明确的定义位置。控制流汇合时使用 `phi`：

```llvm
loop:
  %i = phi i32 [ 0, %entry ], [ %next, %body ]
  %next = add i32 %i, 1
```

#### 类型

LLVM IR 类型包括整数、浮点、指针、数组、结构体、向量和函数类型。LLVM 新版本中 opaque pointer 常用 `ptr` 表示指针，而具体加载值的类型由 `load` 指令给出。

### 6.2 用 `opt` 学习 IR

```bash
opt -passes=mem2reg -S hello.ll -o hello-mem2reg.ll
opt -passes=instcombine -S hello.ll -o hello-combine.ll
opt -passes='print<domtree>' -disable-output hello.ll
```

三行都读同一个 `hello.ll`。前两行的 `-S -o` 将变换结果分别写成文本；在第一份的 `add` 里找直接使用参数的加法，在第二份的 `add` 里可以直接读到 `%3 = add nsw i32 %0, %1`，随后的 `ret i32 %3` 返回这个结果。第三行的 `print<domtree>` 打印支配树，`-disable-output` 关闭常规 IR 输出。终端仍会显示分析结果，例如 `DominatorTree for function: add` 和它的入口块。

可以先观察一条 Pass 如何改变 IR，再阅读对应源码。学习顺序可以从 `mem2reg`、`instcombine`、`simplifycfg` 和 `inline` 开始。

需要按指令类型练习时，可配合中文教程阅读。[LLVM IR 入门指南](https://evian-zhang.github.io/llvm-ir-tutorial/)

## 7. LLVM 优化是怎样协作的

优化器把分析和变换组合起来。下图给出一组常见工作，第 7.4 节的命令可以查看本机 O2 管线的实际顺序。

```mermaid
flowchart TD
  input["输入 LLVM IR"] --> canonical["规范化"]
  canonical --> scalar["标量优化"]
  scalar --> inline["函数内联和 IPO"]
  inline --> loop["循环优化"]
  loop --> vector["向量化"]
  vector --> cleanup["清理和简化"]
  cleanup --> codegen["交给后端"]
```

### 7.1 一个简单的优化例子

输入 IR：

```llvm
define i32 @f(i32 %x) {
entry:
  %a = add i32 %x, 0
  %b = mul i32 %a, 1
  ret i32 %b
}
```

`instcombine` 可以把它简化成：

```llvm
define i32 @f(i32 %x) {
entry:
  ret i32 %x
}
```

这种优化不需要知道目标 CPU 的具体寄存器。目标相关的成本判断会在后端或目标变换中继续进行。

### 7.2 优化级别

常见优化级别如下：

| 级别 | 主要目标 |
|---|---|
| `-O0` | 编译快、便于调试 |
| `-O1` | 基本优化，编译时间较低 |
| `-O2` | 常用的平衡配置 |
| `-O3` | 更积极地追求运行速度 |
| `-Os` | 尝试减少代码体积 |
| `-Oz` | 更积极地减少代码体积 |

具体启用的 Pass 会由 LLVM 版本、目标和命令行选项共同决定。

### 7.3 先认出优化机会

读一段 IR 时，可以先问三个问题：哪个值算了两遍？哪条指令的结果没人用？哪次访存对程序的结果有影响？下面的名称都可以在 `opt --print-passes` 中查到。

| Pass | 用一个例子理解它 | 什么时候可以这样改 |
|---|---|---|
| `mem2reg`（局部变量提升） | 把“写局部变量，再读回来”改成直接使用写入的值。两个分支写入不同值时，可以在汇合处用 `phi` 选值 | 典型输入是函数入口处的 `alloca`，其地址只用于可提升的读写。这里得到的是 SSA 值，物理寄存器由后端分配 |
| `sroa`（拆分局部存储） | 局部结构体的两个字段分别读写时，可把它们拆开，再分别提升为 SSA 值 | 能识别访问的字节范围，并证明拆分保持原有读写效果 |
| `instcombine`（指令合并与化简） | 整数 `x + 0` 化简成 `x` | 重写规则满足该 IR 操作的语义。浮点数有舍入和有符号零等额外约束 |
| `simplifycfg`（简化控制流图） | 条件恒真的分支可改成无条件跳转，进而清除不可达的块 | 仍然执行原程序能走到的路径及其副作用 |
| `gvn`（全局值编号） | 已有 `a + b` 的结果，后面再算相同的和时直接复用 | 前一个结果在到达使用点的所有路径上都可用。复用内存读取还要证明中途没有可能改变该值的写入 |
| `dce`（死代码消除） | 删除结果无人使用的普通整数乘法 | 删除指令能保留可观察行为。返回值无人使用的函数调用仍可能打印内容 |
| `dse`（死存储消除） | `*p = 1; *p = 2;` 中，第一次写可以删除 | 普通写入被完整覆盖，期间没有读取能观察到它。`volatile` 写入本身可观察 |
| `licm`（循环不变量代码移动） | 将循环里每次都计算的整数乘积 `a * b` 提到循环入口之前 | 操作数在循环中不变，而且提前执行安全。把可能访问无效指针的读取移到零次迭代的循环外就需要额外证明 |
| `inline`（函数内联） | 把 `twice(3)` 的调用展开成函数体，后续 Pass 就能把 `3 + 3` 算成 6 | 函数体可用、调用允许内联；实际管线还会权衡代码体积与收益 |
| `loop-vectorize`（循环向量化） | 把若干次迭代的逐元素加法打包为一次向量加法 | 跨迭代依赖允许并行，目标成本模型判断值得做。元素个数不足一组时还要处理剩余元素 |

### 7.4 同一段 IR，三种不同的删除理由

在 Linux 的空目录中运行下面各段命令，需要同一版本的 LLVM 工具。在第 24 节的源码构建中，可用 `ninja -C build opt` 构建优化器，并把 `build/bin` 的绝对路径加到 `PATH`。

```bash
cat > reuse.ll <<'EOF'
define i32 @reuse(i32 %a, i32 %b, ptr %out) {
entry:
  %first = add i32 %a, %b
  store i32 %first, ptr %out
  %again = add i32 %a, %b
  %unused = mul i32 %a, 9
  store i32 7, ptr %out
  ret i32 %again
}
EOF

opt -S -passes=gvn reuse.ll -o reuse.gvn.ll
opt -S -passes=dce reuse.ll -o reuse.dce.ll
opt -S -passes=dse reuse.ll -o reuse.dse.ll
```

`cat > reuse.ll <<'EOF'` 将两行标记之间的正文原样写进 `reuse.ll`。三条 `opt` 的 `-S` 都要求文本 IR，`-o` 后是各自的输出。对照 `-passes=gvn` 的 `ret i32 %first`、`-passes=dce` 中消失的 `%unused`、`-passes=dse` 中保留的 `store i32 7`，就能分辨每次删除的依据。

三条命令都从原文件开始。打开输出文件，分别回答三个问题。

1. **GVN 复用了哪个值？** 返回指令可以直接引用第一次加法的结果；函数参数在两次加法之间没有变化。
2. **DCE 为什么能删掉乘法？** 从 `%unused` 沿使用关系查找，没有任何指令读取它。乘法本身也没有副作用。
3. **DSE 为什么能删掉第一次写？** 两条 `store` 写入同一地址、同样宽度，中间没有读内存的操作。调用方最终只会读到 7。若在两次写之间加入可能读取 `%out` 的外部函数调用，这个理由就不再成立。

再把三个 Pass 串起来，观察最终保留的计算和写入。下面是便于观察的教学顺序。实际的 O2 管线会重复使用一些变换，具体顺序可用第二条命令查看（输出在标准错误）。

```bash
opt -S -passes='function(gvn,dse,dce)' reuse.ll -o reuse.final.ll
opt -passes='default<O2>' -debug-pass-manager -disable-output reuse.ll
```

`function(gvn,dse,dce)` 指定在函数上依次运行三个 Pass。第二条用 `default<O2>` 换成默认 O2 管线；`-debug-pass-manager` 打印形如 `Running pass: …` 的执行记录，`-disable-output` 省去最终 IR。

LLVM 18.1.3 串联执行后的函数体只剩三条指令。返回值来自加法，调用方还能在 `%out` 处读到 7。

```llvm
%first = add i32 %a, %b
store i32 7, ptr %out, align 4
ret i32 %first
```

### 7.5 一条循环里，哪些工作适合提前做？

```c
void scale(unsigned *restrict dst, const unsigned *restrict src,
           unsigned n, unsigned a, unsigned b) {
    for (unsigned i = 0; i < n; ++i)
        dst[i] = src[i] + a * b;
}
```

先用手推两次迭代。第 0 次需要 `src[0]`，第 1 次需要 `src[1]`，两次用到的 `a * b` 却完全相同。无符号整数乘法可以安全地提前计算，LICM 有机会把它移到循环外。`restrict` 提供了指针访问约束；对满足这些约束的调用，向量化器可以利用它判断输入和输出之间的依赖。

```mermaid
flowchart TD
  head["进入循环前"] --> bias["LICM 可在这里计算 bias = a * b"]
  bias --> test{"还有元素？"}
  test -->|有| body["读取 src，加上 bias，写入 dst"]
  body --> test
  test -->|无| done["返回"]
```

把这段 C 保存为 `scale.c`，执行 `clang -O3 -Rpass=loop-vectorize -Rpass-missed=loop-vectorize -S -emit-llvm scale.c -o scale.ll`。先读终端中的优化说明，再找 IR 里的向量类型，例如 `<4 x i32>` 表示一组四个 32 位整数。具体宽度和是否向量化取决于目标 CPU、成本模型和 LLVM 版本。

`-O3` 启用较积极的优化；`-Rpass=loop-vectorize` 请求输出成功说明（如 `vectorized loop`），`-Rpass-missed=loop-vectorize` 请求输出未能向量化的说明。`-S -emit-llvm -o scale.ll` 将优化后的文本 IR 保存下来。手算可用 `src = [1, 2]`、`a = 2`、`b = 3`：乘积为 6，两次写入分别是 7 和 8。

想从命令名找到源码时，先在 `llvm/lib/Passes/PassRegistry.def` 搜索对应的名字，再到 `llvm/test/Transforms/` 看同名主题的测试，例如 `GVN/`、`DeadStoreElimination/`、`LICM/`。测试里的 `RUN` 行给出管线，`CHECK` 行指出要观察的变化。

## 8. 后端如何把 IR 变成机器指令

```mermaid
flowchart TD
  ir["优化后的 LLVM IR"] --> lowering["目标相关 lowering"]
  lowering --> legalize["类型和操作合法化"]
  legalize --> isel["指令选择"]
  isel --> mir["Machine IR"]
  mir --> sched["指令调度"]
  sched --> reg["寄存器分配"]
  reg --> frame["栈帧和调用约定"]
  frame --> emitter["AsmPrinter / MC"]
  emitter --> obj["汇编或 ELF"]
```

### 8.1 指令选择

指令选择把 `add`、`load`、`br` 和 `call` 等目标无关操作转换成目标指令。目标后端可以使用 SelectionDAG、GlobalISel 或目标专用选择器。

```text
LLVM IR
  %sum = add i32 %a, %b

Machine IR
  %v3 = ADD %v1, %v2

寄存器分配后
  ADD a0, a0, a1
```

#### 自己的 ISA 有向量加法，怎样让 LLVM 选中它？

假设硬件指令叫 `my.vadd.i32 vd, vs1, vs2`。三个操作数都是 128 位向量寄存器，每个寄存器装四个 32 位整数。指令同时计算四个结果：第 `i` 路只读取两个输入的第 `i` 路，和保留低 32 位。例如 `[1, 2, 0xffffffff, 4] + [10, 20, 1, 40]` 得到 `[11, 22, 0, 44]`。第三路的进位不会传给第四路。假设这条指令没有掩码、内存访问或隐式状态变化。

**这个语义已经能写成标准 LLVM IR 的 `add <4 x i32>`。通常要改的是目标后端：告诉 LLVM 这个类型放在哪里、这个操作怎样选指令、这条指令怎样编码。** 如果起点是标量 C 循环，还要先看中端是否生成了向量 IR。

```mermaid
flowchart TD
  loop["标量循环：每次做一次加法"] -->|向量化成功| ir["LLVM IR：add 四路 i32"]
  direct["显式向量源码或手写 IR"] --> ir
  ir --> legal{"目标特性开启，类型和加法都受支持？"}
  legal -->|是| isel["指令选择：MY_VADD_I32，操作数是虚拟寄存器"]
  legal -->|否| fallback["按后端规则拆成较窄向量或标量"]
  isel --> ra["寄存器分配：为三个操作数选物理寄存器"]
  ra --> mc["MC 编码器：写入 opcode 和寄存器编号"]
  asm["手写 my.vadd.i32 汇编"] -->|汇编器匹配助记符| mc
  mc --> elf["ELF .o 的代码节：指令字节"]
```

**第一步：用已有后端观察一条真实的下降路径。** 在 Linux 的空目录中把下面内容保存为 `add4.ll`。函数参数都是地址，因此实验可以专注于函数体内的加法。两条 `load` 各读 16 字节，`align 4` 表示地址只保证 4 字节对齐；`store` 将四路结果写回 `out`。

```llvm
define void @add4(ptr %out, ptr %a, ptr %b) {
entry:
  %x = load <4 x i32>, ptr %a, align 4
  %y = load <4 x i32>, ptr %b, align 4
  %z = add <4 x i32> %x, %y
  store <4 x i32> %z, ptr %out, align 4
  ret void
}
```

```bash
llc -mtriple=riscv64 -mattr=+v -O2 -stop-after=finalize-isel add4.ll -o rvv.mir
llc -mtriple=riscv64 -mattr=+v -O2 add4.ll -o rvv.s
llc -mtriple=riscv64 -mattr=-v -O2 add4.ll -o scalar.s
```

`-mtriple=riscv64` 选择 64 位 RISC-V，`-mattr=+v` 开启标准向量扩展，`-mattr=-v` 关闭它。`-O2` 选择后端优化级别，`-o` 指定输出文件。可在 x86 Linux 主机上交叉生成这些文件。下面是 LLVM 18.1.3 对同一份输入的实际输出节选。

| 打开哪个文件 | 执行后能看到什么 |
|---|---|
| `rvv.mir` | `-stop-after=finalize-isel` 在指令选择后停止。搜 `PseudoVADD_VV_M1`，结果类似 `%5:vr = PseudoVADD_VV_M1 … %3, … %4, …`。此时已选中向量加法伪指令，`%3`、`%4`、`%5` 是虚拟寄存器 |
| `rvv.s` | 默认输出最终汇编。下面两条读取把数据放进 `v8`、`v9`；`vadd.vv` 一次计算四路，结果可覆盖已用完的源寄存器 `v8` |
| `scalar.s` | 相同 IR 得到了八条 `lw`、四条标量 `add`、四条 `sw`。一次向量 IR 加法可以对应多条机器指令 |

```asm
vsetivli zero, 4, e32, m1, ta, ma
vle32.v  v8, (a1)
vle32.v  v9, (a2)
vadd.vv  v8, v8, v9
vse32.v  v8, (a0)
ret
```

第一行为 RVV 设置本次处理 4 个元素、每个元素 32 位，`m1` 表示每组用一个向量寄存器。`ta`、`ma` 是尾部和被屏蔽元素的处理策略。这个例子展示标准 RVV 的实现；固定四路、没有可变向量长度状态的自定义 ISA 可以直接选到一条真实指令。读当前仓库的 RVV 实现时，可以从这三处对照真实指令、伪指令和带向量长度的匹配规则。[真实指令 VADD_V](../../../llvm-project/llvm/lib/Target/RISCV/RISCVInstrInfoV.td) · [PseudoVADD](../../../llvm-project/llvm/lib/Target/RISCV/RISCVInstrInfoVPseudos.td) · [riscv_add_vl 选择规则](../../../llvm-project/llvm/lib/Target/RISCV/RISCVInstrInfoVVLPatterns.td)

**第二步：把自定义指令接入目标后端。** 下面沿用后端专题第 16 节里的 RISC-V 自定义扩展示例，借用它的 R 型编码。假设目标已经有独立的 128 位寄存器类 `V128`，并选用 SelectionDAG。`V128`、`HasMyVec` 和 `my.vadd.i32` 都是教学用名。若是全新 ISA，换成自己手册规定的指令格式和寄存器编号。[自定义后端专题，第 16 节](./LLVM后端与自定义指令集.md)

| 在哪里改 | 具体要解决什么 |
|---|---|
| `*Features.td`、`*RegisterInfo.td` | 定义扩展开关及谓词 `HasMyVec`，让指令选择和汇编器都能检查它。给 `V128` 列出物理寄存器、各自的硬件编码，以及可保存的类型 `v4i32`。已有合适寄存器类时直接复用 |
| `*ISelLowering.cpp` | 只在子目标启用扩展时注册类型与操作。确认类型合法化会保留 `v4i32`，操作合法化会保留 `ISD::ADD`；若加法在这里就被拆成四个标量，后面的向量指令规则匹配不到它 |
| `*InstrInfo*.td` | 定义指令输入、输出、助记符、字段编码，再写从 `add` 到目标 opcode 的匹配规则。把新文件 `include` 进目标的 `*InstrInfo.td`，重新构建 `llc`、`llvm-mc`、`llvm-objdump` |
| 数据进出向量寄存器的路径 | 给示例中的 `load`、`store` 选择可用实现。若硬件只支持 16 字节对齐而 IR 只保证 4 字节，就需要合法的非对齐实现或拆分。若新增物理寄存器组，还要接好复制、溢出保存与恢复；若要用它传参或返回，再按 ABI 定义位置及保存规则 |

以一个采用 SelectionDAG 的固定宽度后端为例，合法化设置的核心形状如下。类名和特性查询函数要与自己的 Target 一致。

```cpp
if (Subtarget.hasMyVec()) {
  addRegisterClass(MVT::v4i32, &MyTarget::V128RegClass);
  setOperationAction(ISD::ADD, MVT::v4i32, Legal);
}
```

下面的 TableGen 片段分成两项。`RVInstR` 描述一条真实机器指令，`Pat` 告诉选择器在看到哪种计算时使用它。已有合法向量类型和寄存器类时，这两项往往就是新增普通算术指令的主要改动。

```tablegen
let Predicates = [HasMyVec] in {
  let hasSideEffects = 0, mayLoad = 0, mayStore = 0, isCommutable = 1 in
  def MY_VADD_I32 : RVInstR<0b0000001, 0b000, OPC_CUSTOM_0,
      (outs V128:$rd), (ins V128:$rs1, V128:$rs2),
      "my.vadd.i32", "$rd, $rs1, $rs2">;

  def : Pat<(v4i32 (add V128:$a, V128:$b)),
            (MY_VADD_I32 V128:$a, V128:$b)>;
}
```

`outs` 和 `ins` 约束分配器只能选该类寄存器；`isCommutable` 表示两个输入可以交换。选择后可以先看到形如 `%dst = MY_VADD_I32 %a, %b` 的 MIR，分配后才出现 `my.vadd.i32 v1, v2, v3` 这样的物理寄存器写法。若已有另一条合法指令匹配同一运算，需明确子目标上的选择条件并用 CodeGen 测试固定预期。若沿用 RVV 的 lowering，选择器还可能看到带 VL 的目标节点，要匹配实际到达的节点。若目标使用 GlobalISel，则检查 Legalizer 对 `G_ADD <4 x s32>` 的规则、寄存器 bank 和目标选择器能否导入或实现相应匹配。

**第三步：单独核对一条指令的字节。** 本例约定 `funct7=1`、`funct3=0`、`opcode=0x0b`。操作数取 `vd=v1`、`vs1=v2`、`vs2=v3`，硬件编号分别为 1、2、3。按 R 型从高位到低位排列：

```text
字段      funct7    rs2    rs1    funct3   rd     opcode
位段      31..25   24..20 19..15 14..12  11..7    6..0
取值      0000001  00011  00010   000    00001   0001011
```

拼起来是 `0x0231008b`，小端代码节里的四个字节是 `8b 00 31 02`。可以先用原版 LLVM 的 `.insn` 核对字段排列。这里借 `x1/x2/x3` 提供编号，向量语义由你的 ISA 定义。

```bash
printf '.insn r 0x0b, 0, 1, x1, x2, x3\n' > bits.s
llvm-mc -triple=riscv64 -show-encoding bits.s
llvm-mc -triple=riscv64 -filetype=obj bits.s -o bits.o
llvm-objdump -s -j .text bits.o
```

第一行生成汇编输入。第二行指定目标并打印 `encoding: [0x8b,0x00,0x31,0x02]`；第三行的 `-filetype=obj` 将字节装入 ELF；第四行用 `-s` 显示原始内容、`-j .text` 只看代码节，输出含有 `8b003102`。以上字节已实测。

**怎样验收自己的后端？** 在完成实现的工具链上，分三次检查，各自能定位不同的问题。

1. **MC 测试。** 汇编 `my.vadd.i32 v1, v2, v3`，用 `llvm-mc -show-encoding` 比对上述字节，再用 `llvm-objdump -d` 连同目标特性参数反汇编回原助记符。关闭该特性时，汇编器应拒绝这条助记符。
2. **CodeGen 测试。** 用同一份 `add4.ll`，将上面 `llc` 命令中的 `+v` 换为自己注册的特性。查 MIR 中的 `MY_VADD_I32` 和最终汇编的 `my.vadd.i32`；关闭特性后查回退序列。这里寄存器由分配器决定，测试可匹配操作码，无需固定 `v1/v2/v3`。
3. **语义测试。** 用模拟器或硬件运行上面的四路输入并逐元素比较输出，尤其检查第三路溢出后为 0、第四路仍为 44。编译和编码检查覆盖的是生成过程，执行才能核对硬件行为。

如果 `add4.ll` 已能选中自定义指令，但 C 循环仍生成标量加法，先用 `clang -O3 -S -emit-llvm` 加上目标和扩展选项观察优化后的 IR。只有标量 `add i32` 时，再查循环依赖、别名、访存对齐以及目标向量化成本（TTI）；已经有 `add <4 x i32>` 时，回到合法化和指令选择。普通逐路整数加法可以从标准 IR 自动匹配；饱和加法应从对应的饱和语义（如 `llvm.sadd.sat`）出发，带掩码或不同溢出行为的指令也要核对各路结果后再建立规则。

如果硬件还支持异步搬运或专用矩阵累加器，可以对照第 3.1 节的[LLVM IR 的表达边界与 MLIR 方言的选择](#llvm-ir-的表达边界与-mlir-方言的选择)。

### 8.2 指令调度

调度器依据数据依赖、指令延迟和处理器资源安排机器指令顺序。它会尽量隐藏访存延迟和执行单元空闲时间。

### 8.3 寄存器分配

Machine IR 中的虚拟寄存器需要映射到物理寄存器。寄存器不足时，后端会生成 spill 和 reload，把值临时保存到栈槽。

### 8.4 栈帧和调用约定

后端需要知道参数、返回值、callee-saved 寄存器、栈对齐和函数序言尾声。ABI 规则由调用约定、寄存器信息和 FrameLowering 共同实现。

### 8.5 目标后端源码位置

以 RISC-V 为例：

```text
llvm/lib/Target/RISCV/
├── RISCVInstrInfo.td          指令和操作数
├── RISCVRegisterInfo.td       寄存器和寄存器类
├── RISCVISelLowering.cpp      IR lowering
├── RISCVInstrInfo.cpp         机器指令辅助逻辑
├── RISCVFrameLowering.cpp     栈帧、序言和尾声
├── RISCVCallingConv.td        调用约定
├── RISCVSubtarget.cpp         CPU 和 ISA 特性
└── MCTargetDesc/              编码、汇编和 ELF
```

## 9. 汇编、目标文件和 ELF

### 9.1 汇编器和反汇编器

```bash
llvm-mc -triple=x86_64-pc-linux-gnu -filetype=obj hello.s -o hello.o
llvm-objdump -d hello.o
llvm-mc -triple=x86_64-pc-linux-gnu -show-encoding hello.s
```

输入沿用第 2 节的 `hello.s`。第一行的 `-triple` 选择 x86-64 Linux GNU 目标，`-filetype=obj -o hello.o` 把编码封装为 ELF 目标文件。第二行的 `-d` 从该文件解码，能看到 `<add>` 和 `8d 04 37`。第三行仍读汇编文本，`-show-encoding` 直接在指令旁打印 `encoding: [0x8d,0x04,0x37]`。

`llvm-mc` 可以把汇编文本转换为机器编码，也可以打印编码信息。`llvm-objdump` 可以把机器编码反汇编为汇编文本。

### 9.2 ELF 目标文件

编译器通常先生成可重定位目标文件。它还包含尚未确定的符号地址和 relocation。

```mermaid
flowchart LR
  source["源文件"] --> code["代码 section"]
  source --> data["数据 section"]
  source --> symbols["符号表"]
  source --> relocs["重定位表"]
  code --> obj["ELF .o"]
  data --> obj
  symbols --> obj
  relocs --> obj
```

```bash
llvm-readobj -h hello.o
llvm-readobj -S hello.o
llvm-readobj -r hello.o
llvm-nm hello.o
```

四条都是读取操作，结果直接显示在终端。`-h` 看 ELF 文件头（`Relocatable`），`-S` 看节（如 `.text`），`-r` 看需修正的位置（本例可在 `.rela.eh_frame` 看到对代码节的引用）。`llvm-nm` 默认打印符号，在 `add` 和 `main` 前的 `T` 表示它们定义在代码段。

## 10. LLD 如何参与

LLD 读取目标文件、共享库和静态库，解析符号，合并 section，应用 relocation，并输出 Linux ELF 可执行文件或共享对象。

```mermaid
flowchart TD
  inputs[".o、.a、.so"] --> parse["解析 ELF 输入"]
  parse --> symtab["构建全局符号表"]
  symtab --> sections["合并和布局 section"]
  sections --> reloc["应用 relocation"]
  reloc --> segments["生成 program header"]
  segments --> output["可执行文件或共享对象"]
```

常见命令：

```bash
clang -fuse-ld=lld hello.o -o hello
llvm-readobj -h -l -S hello
```

`-fuse-ld=lld` 让 Clang 驱动选择 LLD；`-o hello` 命名可执行文件。第二条读链接产物，`-h` 看文件类型，`-l` 看装载用的程序头，`-S` 看节表。此时能找到 `PT_LOAD` 段；默认启用 PIE 的 Linux 工具链会把可执行文件标为 `SharedObject`（ELF 类型 `ET_DYN`）。

编译器后端负责生成目标文件中的机器代码，LLD 负责把多个目标文件组合起来。两者通过 ELF 符号和 relocation 协作。

### 10.1 跟着一个符号读 LLD

对照源码时，可以打开[原笔记调用关系图](#原笔记调用关系图)，按函数查看[逐步走读和代码摘录](#原笔记源码走读)。

第 26 节的 `main.o` 引用函数 `bump`，`bump.o` 给出定义。要看 LLD 怎么把这两者接起来，先分清两张表：**每个输入文件的符号数组**按 ELF 符号编号访问，**本次链接的全局符号表**按名字查找。这样，来自不同文件的非局部符号引用可以指向同一个解析结果。局部符号只在各自文件内有效。

```mermaid
flowchart TD
  entry["lldMain 分派到 ELF 的 link"] --> ctx["创建 Ctx，initContext 建立符号表"]
  ctx --> driver["linkerMain 解析参数、创建输入文件、确定目标架构"]
  driver --> work["LinkerDriver::link 处理输入"]
  work --> files["parseFiles 按输入类型分派"]
  files --> obj["ObjFile::parse 读取节表和符号"]
  obj --> resolve["initializeSymbols 解析非局部符号"]
  resolve --> sections["initSectionsAndLocalSyms 初始化节和局部符号"]
  sections --> checkDefs["postParse 补全定义所属的节，收集冲突"]
  checkDefs --> report["驱动汇总重复定义诊断"]
```

**第一步：收集输入。** `lld::elf::link` 创建 ELF 专用的 `Ctx`，`initContext` 为本次链接建立 `ctx.symtab`。`LinkerDriver::linkerMain` 处理参数、配置并初始化 LLVM，随后由 `createFiles` 准备输入。进入 `LinkerDriver::link` 后，`--trace-symbol=bump` 会在符号表里标记要跟踪的名字；`-u bump` 会在读文件前建立对该名字的未定义引用，从而可以触发归档成员提取。[驱动源码](../../../llvm-project/lld/ELF/Driver.cpp)

**第二步：按文件类型读取。** 当前常规入口为 `parseFiles → doParseFiles → doParseFile`；单个文件入口 `elf::parseFile` 也会分派到 `doParseFile`。[输入解析源码](../../../llvm-project/lld/ELF/InputFiles.cpp)

| 输入 | 解析时做什么 |
|---|---|
| 普通 ELF 目标文件 `.o` | `ObjFile<ELFT>::parse` 读取节表，处理 `SHT_GROUP`、依赖库声明等特殊节，再由 `initializeSymbols` 处理符号。还可按目标查看 `SHT_ARM_ATTRIBUTES` 分支 |
| 静态库中可按需提取的成员 | `parseLazy` 先登记可提供的定义。若 `main.o` 需要的 `bump` 在某个成员中，就可提取该成员继续解析 |
| 共享库 `.so` 或 LLVM bitcode | 分别走 `SharedFile` 或 `BitcodeFile` 的解析路径。涉及 LTO 时，`compileBitcodeFiles` 生成的目标文件还要进行节和符号处理，见第 13 节 |
| 作为数据嵌入的原始二进制文件 | `BinaryFile::parse` 建立输入数据节。名为 `foo` 的输入得到 `_binary_foo_start`、`_binary_foo_end`、`_binary_foo_size`，供程序按名引用 |

**第三步：确定定义并补全位置信息。** `ObjFile::initializeSymbols` 用 `getELFSyms` 读取 ELF 符号表项。对本例，`main.o` 提供的是未定义引用，`bump.o` 提供定义，`Symbol::resolve` 按规则处理同名候选。之后 `initSectionsAndLocalSyms` 建立输入节和局部符号，`postParse` 才能把选中定义的 `Defined::section` 指向实际的节。想跟踪一次真实输入，可以在第 26 节生成两个目标文件后运行：

```bash
clang -fuse-ld=lld main.o bump.o -Wl,--trace-symbol=bump -o demo
```

`-Wl,` 将逗号后的参数交给链接器；`--trace-symbol=bump` 要求报告哪些输入引用或定义 `bump`。`-fuse-ld=lld` 选择 LLD，`-o demo` 保存链接结果。

本机输出的两行正好对应这两个目标文件：

```text
main.o: reference to bump
bump.o: definition of bump
```

如果两个普通目标文件都给出一个强定义，仅比较文件名还不足以判断冲突。`ObjFile::postParse` 会检查 TLS 类型是否匹配、定义所在的节是否已被丢弃，并排除弱定义等情况。剩余的重复定义加入 `ctx.duplicates`，由驱动调用 `reportDuplicate`。诊断里的 `getObjMsg` 会尝试显示包含该位置的符号；如果局部符号尚未就绪或没有匹配项，它可以显示节名和偏移。[符号解析](../../../llvm-project/lld/ELF/Symbols.cpp) · [诊断位置](../../../llvm-project/lld/ELF/InputSection.cpp)

### 10.2 源码中的对象怎样协作？

下图用来辨认对象之间的关系。[原笔记类图](#原笔记类图)还展开了各类的字段、`resolve` 重载和 `overwrite` 方法。

```mermaid
classDiagram
  CommonLinkerContext <|-- Ctx
  Ctx *-- LinkerDriver
  Ctx *-- SymbolTable
  LinkerDriver --> InputFile
  SymbolTable --> Symbol
  InputFile --> Symbol
  InputFile <|-- ELFFileBase
  ELFFileBase <|-- ObjFile
  ELFFileBase <|-- SharedFile
  InputFile <|-- BitcodeFile
  InputFile <|-- BinaryFile
```

| 读到的字段 | 当前源码中的类型或含义 |
|---|---|
| `Ctx::driver`、`Ctx::symtab` | 同一次 ELF 链接使用的驱动和符号表；后者是 `std::unique_ptr<SymbolTable>` |
| `LinkerDriver::files`、`lto`、`archiveFiles` | 输入列表为 `SmallVector<std::unique_ptr<InputFile>, 0>`；`lto` 持有 `BitcodeCompiler`；归档信息列表用 `SmallVector<std::pair<StringRef, unsigned>, 0>` |
| `SymbolTable::symVector` | `SmallVector<Symbol *, 0>`，便于遍历已登记的符号。常见符号类别有 `Undefined`、`Defined`、`CommonSymbol`、`SharedSymbol`、`LazySymbol` |
| `InputFile::symbols`、`sections` | 前者是 `std::unique_ptr<Symbol *[]>`，后者是 `SmallVector<InputSectionBase *, 0>`。`ObjFile::shndxTable` 用于查扩展节编号 |

源码可从这三个头文件进入。[Ctx 与驱动](../../../llvm-project/lld/ELF/Config.h) · [符号表](../../../llvm-project/lld/ELF/SymbolTable.h) · [输入对象](../../../llvm-project/lld/ELF/InputFiles.h)

### 10.3 从符号解析读到最终布局

- **名字和可见性。** 在驱动中搜索 `declareSymbols`、`excludeLibs`、`scanVersionScript`，观察链接脚本和版本脚本何时影响符号。跟踪归档符号、运行库调用、LTO、`--wrap` 或 ARM CMSE 时，可分别查看 `handleUndefined`、`handleLibcall`、`compileBitcodeFiles`、`redirectSymbols` 和 `processArmCmseSymbols` 及其调用位置。
- **从符号到节。** `replaceCommonSymbols` 为最终保留的 COMMON 定义分配 BSS 存储并改写符号。文件集合确定后，驱动收集输入节，根据 strip 选项去掉调试节及相关重定位节，按需写出依赖文件，再进行输出节分配、合并和布局。跟踪重定位时可对照 `-r`、`SHF_LINK_ORDER` 和 `SHT_REL/SHT_RELA` 的处理。[ELF 驱动](../../../llvm-project/lld/ELF/Driver.cpp) · [LLD 实现机制中的输出节、重定位与 GOT/PLT](./lld-实现机制详解.md)
- **继续读源码时的三个问题。** 哪些步骤能按文件用 `parallelForEach` 并行，哪些需要等符号解析完成？线程局部符号 `STT_TLS` 的值怎样区别于普通地址？从输入节进入 `OutputSection` 的过程中，`dyn_cast` 怎样选择具体对象类型？遇到容器和字符串视图时可回看第 4.1 节的 `SmallVector`、`StringRef`。

## 11. compiler-rt 和 Sanitizer 做什么

compiler-rt 是 LLVM 的运行时项目，常见内容有：

| 部分 | 作用 |
|---|---|
| `builtins` | 编译器需要的整数运算、浮点运算和 ABI 辅助函数 |
| `sanitizer_common` | Sanitizer 共享运行时基础设施 |
| AddressSanitizer | 检测越界、use-after-free 等内存错误 |
| UndefinedBehaviorSanitizer | 检测多类未定义行为 |
| ThreadSanitizer | 检测数据竞争 |
| MemorySanitizer | 检测未初始化内存使用 |
| profile | 覆盖率和性能剖析运行时 |

Sanitizer 一般由编译期插桩和运行时库共同完成：

```mermaid
flowchart LR
  source["C/C++"] --> clang["Clang CodeGen"]
  clang --> pass["Sanitizer 插桩 Pass"]
  pass --> instrumented["带检查代码的 LLVM IR"]
  instrumented --> backend["LLVM 后端"]
  backend --> exe["可执行文件"]
  runtime["compiler-rt Sanitizer runtime"] --> exe
  exe --> report["错误报告"]
```

把下面的正常访问保存为 `demo.c`，可以只观察插桩和正常执行。

```c
int read_first(const int *p) { return p[0]; }
int main(void) {
    int value = 7;
    return read_first(&value) == 7 ? 0 : 1;
}
```

```bash
clang -fsanitize=address -g -O1 -S -emit-llvm demo.c -o demo.asan.ll
clang -fsanitize=address -g -O1 demo.c -o demo
./demo
echo "$?"
```

第一条用 `-fsanitize=address` 启用 AddressSanitizer，`-g` 加入源码调试信息，`-O1` 做一级优化，`-S -emit-llvm` 输出文本 IR。打开 `demo.asan.ll` 的 `read_first`，可找到检查失败时调用的 `__asan_report_load4`，其中 4 表示读取 4 字节。第二条一直执行到链接，需要工具链提供 ASan 运行时；`-o demo` 指定程序名。本次已核对插桩 IR。所用的 LLVM 18 工具目录缺少 ASan 运行时库；在配齐该库的环境里，第三条执行有效访问，预期无正文，第四条应打印 `0`。

Clang 负责识别 `-fsanitize=address` 并加入相应编译选项。LLVM Pass 负责插桩，compiler-rt 运行时负责分配 shadow memory、拦截函数和输出报告。

## 12. libc、libc++、libc++abi 和 libunwind

这些库属于运行时和标准库层，和 LLVM 编译器基础设施配合使用：

```mermaid
flowchart TD
  app["C/C++ 程序"] --> stdlib["libc / libc++"]
  stdlib --> abi["libc++abi"]
  abi --> unwind["libunwind"]
  app --> compiler["编译器生成的代码"]
  compiler --> builtins["compiler-rt builtins"]
  stdlib --> sys["Linux 系统调用和内核"]
```

| 项目 | 主要职责 |
|---|---|
| `libc` | C 标准库函数实现 |
| `libc++` | C++ 标准库实现 |
| `libc++abi` | C++ ABI、异常和 RTTI |
| `libunwind` | 栈展开和异常处理辅助 |
| `compiler-rt` | 编译器生成的运行时辅助和 Sanitizer |

不同 Linux 发行版也可能使用系统 glibc、系统 libstdc++、系统 libgcc_s 和其他运行时。理解 LLVM 组件时，要把编译器、链接器、标准库和 ABI 分开观察。

## 13. LTO 和 ThinLTO

普通编译通常以单个源文件为单位生成目标文件。LTO 让链接阶段仍然能够看到 LLVM bitcode，从而进行跨文件优化。

```mermaid
flowchart TD
  a["a.c"] --> abc["a.bc"]
  b["b.c"] --> bbc["b.bc"]
  abc --> link["LTO 链接阶段"]
  bbc --> link
  link --> whole["跨模块优化"]
  whole --> backend["目标后端"]
  backend --> exe["ELF executable"]
```

使用第 26.1 节的 `bump.c` 和 `main.c`。保留普通版和 LTO 版的中间文件，可以对照链接器接收到的内容。

```bash
clang -flto -O2 -c bump.c -o bump.lto.o
clang -flto -O2 -c main.c -o main.lto.o
llvm-dis bump.lto.o -o -
clang -fuse-ld=lld -flto -O2 main.lto.o bump.lto.o -o app
./app
echo "$?"
```

前两条的 `-flto` 选择完整 LTO，`-O2` 选择优化级别，`-c` 在链接前停止，各自写出一个 bitcode 模块。第三条的 `-o -` 把解码的 IR 打到终端，可看到 `define … @bump`。第四条用 `-fuse-ld=lld` 选择 LLD，在链接时优化 bitcode 并生成可运行的 ELF `app`。执行后无正文，紧接着打印的 `0` 表示跨文件加法仍然正确。

ThinLTO 使用摘要和并行索引降低整体开销。它让模块之间共享优化信息，同时保留较好的并行性。

## 14. 常用 LLVM 工具

| 工具 | 主要作用 |
|---|---|
| `clang` | C/C++ 编译驱动 |
| `clang++` | C++ 编译和链接驱动 |
| `llvm-as` | `.ll` 转 `.bc` |
| `llvm-dis` | `.bc` 转 `.ll` |
| `llvm-link` | 合并 LLVM 模块 |
| `opt` | 运行 LLVM IR Pass |
| `llc` | LLVM IR 转汇编或目标文件 |
| `lli` | 执行 LLVM bitcode 或 JIT |
| `llvm-mc` | 汇编、编码和目标文件生成 |
| `llvm-objdump` | 反汇编和目标文件查看 |
| `llvm-readobj` | 查看 ELF header、section 和 relocation |
| `llvm-nm` | 查看符号 |
| `llvm-size` | 查看 section 大小 |
| `llvm-dwarfdump` | 查看 DWARF 调试信息 |
| `llvm-config` | 查询 LLVM 构建参数和库 |
| `llvm-tblgen` | 处理 TableGen 描述 |
| `FileCheck` | 检查测试输出 |
| `lit` | 运行 LLVM 测试 |

### 14.1 一组完整练习命令

```bash
cat > add.c <<'EOF'
int add(int a, int b) { return a + b; }
EOF

clang -S -emit-llvm -O0 -Xclang -disable-O0-optnone add.c -o add.ll
llvm-as add.ll -o add.bc
llvm-dis add.bc -o -
opt -passes='default<O1>' add.ll -S -o add.opt.ll
llc add.opt.ll -o add.s
llvm-mc -triple=x86_64-pc-linux-gnu -filetype=obj add.s -o add.o
llvm-readobj -h -S -r add.o
llvm-objdump -d add.o
```

| 步骤 | 选项和观察结果 |
|---|---|
| 写 `add.c`，生成 `add.ll` | `cat` 的正文保存为一个加法函数。`-S -emit-llvm` 输出文本 IR，`-O0` 保留初始栈槽，`-Xclang -disable-O0-optnone` 允许随后用 `opt` 改写函数 |
| 汇编、读回 IR | `llvm-as` 写出二进制 `add.bc`；`llvm-dis -o -` 将它还原到终端，能找到 `define … @add` 和 `add nsw i32` |
| 优化 → `add.opt.ll` | `-passes='default<O1>'` 选择标准一级优化管线，`-S` 保留文本。在 `add` 中只需一次加法并返回 |
| 选指令 → `add.s` | `llc` 默认输出汇编，`-o` 给文件命名。在 x86-64 上找 `leal (%rdi,%rsi), %eax` |
| 编码 → `add.o` | `-triple` 指定目标，`-filetype=obj` 生成 ELF；此时指令已经变成字节 |
| 读目标文件 | `llvm-readobj -h -S -r` 显示文件头、节和重定位。`llvm-objdump -d` 列出 `<add>` 的机器字节，其中 `8d 04 37` 是前面的加法 |

## 15. LLVM 测试如何组织

LLVM 大量使用 `lit` 运行测试，使用 `FileCheck` 检查输出。

一个简化的 CodeGen 测试如下：

```llvm
; RUN: llc -mtriple=x86_64-pc-linux-gnu %s -o - | FileCheck %s

; CHECK-LABEL: add:
; CHECK:       leal (%rdi,%rsi), %eax

define i32 @add(i32 %a, i32 %b) {
entry:
  %sum = add i32 %a, %b
  ret i32 %sum
}
```

在 `RUN` 行中，lit 把 `%s` 替换为当前测试文件。`-mtriple` 选择 x86-64 Linux，`-o -` 让 `llc` 向终端输出汇编；管道 `|` 把汇编交给 `FileCheck`。它先用 `CHECK-LABEL` 定位 `add:`，再用 `CHECK` 查找后面的 `leal`。匹配成功时 FileCheck 无输出、状态为 0，lit 将该测试计为通过。

常见测试目录：

| 目录 | 测试内容 |
|---|---|
| `llvm/test/Transforms` | IR Pass |
| `llvm/test/CodeGen/<Target>` | 目标后端代码生成 |
| `llvm/test/MC/<Target>` | 汇编、编码和反汇编 |
| `clang/test` | Clang 前端和 Driver |
| `lld/test/ELF` | Linux ELF 链接器 |
| `compiler-rt/test` | 运行时和 Sanitizer |

## 16. 从哪里读 LLVM 源码

建议围绕一条简单程序跟踪，而不是同时阅读整个仓库。

### 16.1 第一个跟踪目标

使用 `int add(int a, int b) { return a + b; }`，按顺序观察：

```text
clang Driver
  → Clang Parser / Sema
  → Clang CodeGen
  → LLVM IR
  → InstCombine 等 Pass
  → X86 或 RISC-V 指令选择
  → 寄存器分配
  → AsmPrinter
  → llvm-mc / ELF
  → LLD
```

### 16.2 推荐源码顺序

```mermaid
flowchart TD
  basics["LLVM IR 基础"] --> ir["llvm/lib/IR"]
  ir --> pass["Analysis / Transforms"]
  pass --> codegen["CodeGen"]
  codegen --> target["Target/X86 或 Target/RISCV"]
  target --> mc["MC / Object"]
  mc --> lld["lld/ELF"]
  lld --> runtime["compiler-rt 和 libc"]
```

推荐先阅读类和接口，再阅读调用点：

1. 先理解 `Module`、`Function`、`BasicBlock`、`Instruction`。
2. 再阅读一个小 Pass 的 `run` 函数。
3. 再跟踪 `llc` 的目标后端入口。
4. 最后阅读一个目标指令的 TableGen 定义和测试。

## 17. 初学者容易混淆的概念

### LLVM 和 Clang

LLVM 是基础设施集合，Clang 是其中的 C/C++ 前端和驱动。Clang 使用 LLVM IR、优化器和目标后端完成后续编译。

### 编译器和链接器

编译器把一个源文件转换成汇编或目标文件。链接器把多个目标文件、库和启动文件组合成最终 ELF 文件。

### IR 和 Machine IR

LLVM IR 主要保持目标无关性。Machine IR 已经包含目标 opcode、寄存器类和机器操作数。

### Pass 和工具

Pass 是被编译器管线调用的分析或变换组件。`opt` 是一个可以手动运行 IR Pass 的工具。

### Sanitizer 和静态分析

Sanitizer 主要通过插桩和运行时检查发现动态执行中的问题。Clang Static Analyzer 主要进行静态路径分析，两者工作方式和输出时机不同。

## 18. 一条适合零基础的学习路线

```mermaid
flowchart TD
  a["C 语言和汇编基础"] --> b["LLVM IR 语法"]
  b --> c["opt 和基础 Pass"]
  c --> d["Clang 前端流程"]
  d --> e["llc 和 Machine IR"]
  e --> f["X86 或 RISC-V 后端"]
  f --> g["MC 和 ELF"]
  g --> h["LLD 链接器"]
  h --> i["compiler-rt / Sanitizer"]
  i --> j["自定义指令和目标后端"]
```

### 阶段一，建立编译器概念

掌握源代码、汇编、目标文件、可执行文件、ABI、符号和 relocation 的关系。

### 阶段二，学习 LLVM IR

手写简单 `.ll` 文件，使用 `llvm-as`、`llvm-dis`、`opt` 和 `llc` 观察变化。

### 阶段三，理解 Clang

用 `clang -E`、`clang -###`、`-emit-llvm` 和 AST dump 观察前端阶段。

### 阶段四，学习后端

从 RISC-V 或 X86 的一条整数指令开始，追踪指令选择、寄存器分配和编码。

### 阶段五，学习 ELF 和 LLD

观察符号表、section、program header 和 relocation，再阅读 LLD 的输入解析、符号解析和布局流程。

### 阶段六，学习运行时

结合 Sanitizer、compiler-rt builtins、libc 和 C++ ABI，理解编译器生成的代码如何依赖运行时。

## 19. 一个完整的心智模型

```mermaid
flowchart LR
  lang["语言前端，Clang / 其他前端"] --> ir["共同语言，LLVM IR"]
  ir --> middle["中端，Analysis + Transforms"]
  middle --> machine["后端，CodeGen + Target"]
  machine --> mc["MC，汇编和编码"]
  mc --> object["Object，ELF 目标文件"]
  object --> lld["LLD，链接和重定位"]
  runtime["所需运行时库"] --> lld
  lld --> linux["Linux ELF 程序"]
```

理解 LLVM 时，可以始终围绕四个问题展开：

1. 当前数据处于哪一种表示中。
2. 当前组件读取什么信息。
3. 当前组件改变了什么信息。
4. 下一阶段通过什么接口接收结果。

## 20. 实用的源码定位方法

```bash
# 搜索一个类或函数的定义和调用
rg -n "class Function|Function::|run\(" llvm/lib/IR llvm/lib/Transforms

# 搜索某个工具的入口
rg -n "int main|cl::opt" llvm/tools/opt llvm/tools/llc

# 搜索目标指令定义和测试
rg -n "ADD|add" llvm/lib/Target/RISCV llvm/test/CodeGen/RISCV

# 搜索 ELF relocation 相关代码
rg -n "Reloc|relocation|R_RISCV|R_X86_64" llvm lld/ELF
```

在 LLVM 仓库根目录运行。四条命令的 `-n` 都要求显示行号，双引号中是搜索表达式，后面是搜索目录。`|` 表示任选一个模式，`\(` 匹配字面左括号。每次输出的格式都是 `文件路径:行号:匹配文本`。依次可找到 IR 函数实现、工具入口或选项声明、RISC-V 加法指令或测试、ELF 重定位的名字或处理位置。

阅读源码时，先从测试用例进入。测试通常能告诉你输入格式、命令行参数和预期输出，再反向寻找实现函数。

## 21. 最小术语表

| 术语 | 含义 |
|---|---|
| frontend | 把源语言转换为 AST 或 LLVM IR 的部分 |
| AST | 源代码的抽象语法树 |
| MLIR | 支持多种方言和逐步转换的编译器基础设施 |
| dialect / 方言 | 一组相关操作、类型、属性和验证规则 |
| operation / 操作 | MLIR 中的一条计算或控制结构 |
| tensor | 由 SSA 值表示的多维数据结果 |
| memref | 带形状、步长和偏移的内存视图 |
| bufferization | 把 tensor 映射到 memref 的过程 |
| lowering | 把高层表示改写为更低层表示 |
| IR | 编译过程中的中间表示 |
| SSA | 静态单赋值形式，一个值有明确的定义 |
| Pass | 分析或变换 IR 的组件 |
| Machine IR | 目标相关的机器指令表示 |
| backend | 把 IR 转换为目标机器代码的部分 |
| MC | 汇编、编码、解码和目标文件相关层 |
| intrinsic | 编译器理解的内建函数或目标专用操作 |
| ELF | Linux 常用的目标文件和可执行文件格式 |
| symbol | 可以被其他目标文件引用的名称 |
| relocation | 链接时修正地址或符号引用的记录 |
| ABI | 二进制接口约定 |
| LTO | 链接阶段的跨模块优化 |
| JIT | 运行时把 IR 或中间代码编译为机器码 |
| Sanitizer | 通过插桩和运行时检查发现程序错误的工具链 |

## 22. 开始实践前的检查清单

- [ ] 能解释源文件、LLVM IR、汇编、`.o` 和 ELF 可执行文件的关系。
- [ ] 能使用 `clang -emit-llvm` 生成 `.ll` 文件。
- [ ] 能用 `opt` 运行一个简单 Pass。
- [ ] 能用 `llc` 生成目标汇编。
- [ ] 能用 `llvm-readobj` 查看 ELF header、section 和 relocation。
- [ ] 能说明 Clang、LLVM 优化器、目标后端和 LLD 的职责。
- [ ] 能从一个测试文件开始定位 LLVM 源码。
- [ ] 能区分编译期插桩、运行时库和最终错误报告之间的关系。

## 23. LLVM 仓库中其他常见项目

LLVM monorepo 还包含许多面向特定语言、调试器、性能工具和运行时的项目。它们通常复用 `llvm/` 中的 IR、Support、Object、MC 或构建基础设施。

| 项目 | 主要职责 | 与核心 LLVM 的关系 |
|---|---|---|
| `clang-tools-extra` | `clang-tidy`、`clangd` 等工具 | 使用 Clang AST、Sema 和索引能力 |
| `flang` | Fortran 前端 | 生成 LLVM IR 并使用 LLVM 后端 |
| `lldb` | 调试器 | 使用 LLVM Object、Target、Support 和 DWARF 能力 |
| `bolt` | 二进制优化器 | 读取 ELF 和 DWARF，优化已生成的二进制 |
| `openmp` | OpenMP 编译器运行时和支持 | 与 Clang OpenMP lowering 协作 |
| `libclc` | OpenCL 内建函数库 | 面向 GPU 目标提供运行时函数 |
| `mlir` | 多层 IR 基础设施 | 可以逐层 lowering 到 LLVM IR |
| `polly` | 循环和数据局部性优化 | 使用 LLVM 分析结果和变换框架 |
| `parallel-libs` | 并行算法和运行时相关库 | 与并行语言和编译器优化协作 |
| `runtimes` | 统一构建运行时库 | 构建 compiler-rt、libc++、libunwind 等 |
| `llvm-exegesis` | 测量机器指令性能 | 使用 MC 和目标后端生成测试代码 |

一个较完整的协作关系如下：

```mermaid
flowchart TD
  llvmcore["LLVM 核心，IR / Pass / CodeGen / MC"]
  clang["Clang"] --> llvmcore
  flang["Flang"] --> llvmcore
  mlir["MLIR"] --> llvmcore
  polly["Polly"] --> llvmcore
  llvmcore --> lld["LLD"]
  llvmcore --> lldb["LLDB"]
  llvmcore --> bolt["BOLT"]
  clang --> runtimes["compiler-rt / libc++ / libc++abi"]
  clang --> openmp["OpenMP runtime"]
```

这些项目共享基础设施。每个项目仍有独立的命令行工具、测试目录和构建选项。

## 24. Linux 下构建 LLVM 的基本方法

LLVM 使用 CMake 生成构建文件，Ninja 通常用于实际构建。源码目录和构建目录建议分开。

```bash
cd /home/cambricon/Documents/code/llvm-project

cmake -S llvm -B build -G Ninja \
  -DCMAKE_BUILD_TYPE=Debug \
  -DLLVM_ENABLE_PROJECTS="clang;lld" \
  -DLLVM_TARGETS_TO_BUILD="X86;RISCV" \
  -DLLVM_ENABLE_ASSERTIONS=ON

ninja -C build clang llc opt llvm-mc ld.lld
```

`cd` 让后续相对路径从仓库根目录解析。CMake 的 `-S llvm` 选择项目源目录，`-B build` 选择生成目录，`-G Ninja` 选择构建工具；`-D名字=值` 设置下表中的缓存项，引号保护分号分隔的列表。行末反斜杠把多行接成一条命令。配置成功后能看到 `build/CMakeCache.txt` 和 `build/build.ninja`。Ninja 的 `-C build` 表示进入该目录，后面列出要构建的目标；完成后在 `build/bin/` 中能找到所列工具。

常见配置选项：

| 选项 | 作用 |
|---|---|
| `CMAKE_BUILD_TYPE=Debug` | 生成便于源码调试的构建 |
| `CMAKE_BUILD_TYPE=RelWithDebInfo` | 生成带调试信息的优化构建 |
| `LLVM_ENABLE_PROJECTS` | 构建 `clang`、`lld` 等项目 |
| `LLVM_TARGETS_TO_BUILD` | 限定目标后端，缩短编译时间 |
| `LLVM_ENABLE_ASSERTIONS=ON` | 开启大量内部一致性检查 |
| `LLVM_INCLUDE_TESTS=ON` | 构建测试支持 |
| `LLVM_BUILD_EXAMPLES=ON` | 构建示例程序 |

开发后端或 Pass 时，建议先构建单个工具：

```bash
ninja -C build llc opt llvm-mc
```

这次只请求三个工具及其依赖。成功后可以看到 `build/bin/llc`、`build/bin/opt`、`build/bin/llvm-mc`；如果目标已经是最新的，Ninja 会显示 `no work to do`。

修改代码后只重新构建相关目标，可以明显减少等待时间。

### 24.1 运行单个测试

LLVM 测试通常依赖构建目录中的 `llvm-lit` 和工具路径：

```bash
ninja -C build check-llvm
ninja -C build check-llvm-codegen-riscv
ninja -C build check-llvm-mc-riscv
ninja -C build check-clang
ninja -C build check-lld-elf
```

五行分别运行 LLVM 套件、RISC-V 代码生成、RISC-V 汇编编码、Clang 套件、LLD ELF 测试。每行独立运行，`-C build` 指向配置好的构建树。完成时看 lit 的 `Passed`、`Failed` 等汇总；测试数随版本和配置变化。

调试单个测试时，可以直接调用：

```bash
build/bin/llvm-lit -v llvm/test/Transforms/InstCombine
build/bin/llvm-lit -v llvm/test/CodeGen/RISCV
build/bin/llvm-lit -v lld/test/ELF
```

`-v` 在测试失败时显示命令和详细输出；每条命令末尾的目录决定收集哪些测试。三行分别汇总 InstCombine、RISC-V 后端和 ELF 链接测试。若只想看到一个用例的结果，把目录换成该套件中的单个测试文件，用例通过时可看到 `PASS`。

具体测试套件名称会随版本和构建配置变化。目录中的 `lit.cfg.py` 和构建输出可以帮助确认可用名称。

## 25. 从一个问题选择对应模块

遇到问题时，可以先按输入和输出判断负责模块：

| 问题 | 可能负责的模块 |
|---|---|
| 宏展开错误 | Clang Preprocessor、`clang/lib/Lex` |
| 类型检查错误 | Clang Sema、`clang/lib/Sema` |
| AST 结构不符合预期 | Clang Parser、AST |
| LLVM IR 生成错误 | Clang CodeGen |
| IR 优化结果异常 | `llvm/lib/Analysis`、`llvm/lib/Transforms` |
| 没有选择目标指令 | `llvm/lib/CodeGen`、`llvm/lib/Target/<Target>` |
| 寄存器或栈帧错误 | 目标后端 RegisterInfo、FrameLowering、CallingConv |
| 汇编无法解析 | MC AsmParser、目标 `.td` 文件 |
| 机器编码错误 | MC CodeEmitter、Fixup、目标描述 |
| 目标文件 section 异常 | `llvm/lib/Object`、目标 ObjectWriter |
| 符号未定义 | LLD ELF 符号解析、输入库和链接选项 |
| relocation 错误 | LLD ELF Target、LLVM ELF ObjectWriter |
| Sanitizer 没有报告 | Clang 插桩、compiler-rt 运行时、链接配置 |
| C++ 异常或栈展开失败 | libc++abi、libunwind、目标 ABI |

```mermaid
flowchart TD
  symptom["观察到的现象"] --> source{"问题出现在什么产物？"}
  source -->|AST| clang["Clang Parser / Sema / AST"]
  source -->|LLVM IR| codegen["Clang CodeGen / IR Pass"]
  source -->|汇编| backend["Target / CodeGen / MC"]
  source -->|ELF .o| object["Object / ObjectWriter"]
  source -->|链接结果| lld["LLD ELF"]
  source -->|运行时报告| runtime["compiler-rt / libc / ABI"]
```

## 26. 动手追踪：从一行加法到可运行的 ELF

同一个函数在每个模块里长什么样？下面在 **x86-64 Linux** 上编译两个 C 文件。把调用方和实现分开，能在链接前看到一个有待解析的函数名。准备同一版本的 `clang`、`opt`、`llc`、`ld.lld`、`llvm-nm`、`llvm-readobj` 和 `llvm-objdump`，以及本机可链接普通 C 程序的开发环境。下文输出节选来自 LLVM 18.1.3。从空目录开始。

```mermaid
flowchart LR
  c["bump.c"] --> ast["Clang 识别表达式及类型"]
  ast --> raw["bump.ll"]
  raw --> ssa["mem2reg 去掉局部栈槽"]
  ssa --> sum["instcombine 化简加法"]
  sum --> mi["llc 选择 x86 指令"]
  mi --> obj["bump.o 定义 bump"]
  main["main.o 引用 bump"] --> link["LLD 解析符号"]
  obj --> link
  link --> exe["Linux 运行 demo"]
```

### 26.1 Clang 看到了什么？

```bash
cat > bump.c <<'EOF'
unsigned bump(unsigned x) {
    unsigned tmp = x;
    return (tmp + 0u) + 3u;
}
EOF
cat > main.c <<'EOF'
unsigned bump(unsigned);
int main(void) { return bump(4u) == 7u ? 0 : 1; }
EOF
clang -Xclang -ast-dump -fsyntax-only bump.c
clang -O0 -Xclang -disable-O0-optnone -fno-discard-value-names -S -emit-llvm bump.c -o bump.ll
```

前两条 `cat` 各生成一个 C 文件；`>` 指定文件名，`<<'EOF'` 表示直到单独一行 `EOF` 为止都是原样写入的内容。现在 `bump.c` 定义函数，`main.c` 声明并调用它。

第三条中的 `-Xclang -ast-dump` 让前端打印 AST，`-fsyntax-only` 在解析和类型检查后停止。下面按层级摘出返回表达式，省略地址和源位置：

```text
ReturnStmt
  BinaryOperator 'unsigned int' '+'
    ParenExpr
      BinaryOperator 'unsigned int' '+'
        … tmp
        IntegerLiteral 'unsigned int' 0
    IntegerLiteral 'unsigned int' 3
```

第四条的 `-O0` 保留前端生成的读写，`-Xclang -disable-O0-optnone` 允许稍后手动优化。`-fno-discard-value-names` 保留 `%tmp` 等易读的局部名，`-S -emit-llvm -o bump.ll` 指定输出文本 IR。打开文件，从 `entry:` 往下读：

```llvm
%x.addr = alloca i32, align 4
%tmp = alloca i32, align 4
store i32 %x, ptr %x.addr, align 4
%0 = load i32, ptr %x.addr, align 4
store i32 %0, ptr %tmp, align 4
%1 = load i32, ptr %tmp, align 4
%add = add i32 %1, 0
%add1 = add i32 %add, 3
ret i32 %add1
```

### 26.2 两个 Pass 分别改变了什么？

```bash
opt -S -passes=mem2reg bump.ll -o bump.ssa.ll
opt -S -passes=instcombine bump.ssa.ll -o bump.opt.ll
```

两条命令都用 `opt -S` 打印文本 IR，用 `-o` 保存结果。`-passes=mem2reg` 把只在函数内按值读写的可提升栈槽改写为 SSA 值。打开第一步的 `bump.ssa.ll`，现在从参数一路算到返回值：

```llvm
%add = add i32 %x, 0
%add1 = add i32 %add, 3
ret i32 %add1
```

第二步读取刚得到的文件。`-passes=instcombine` 识别出加零恒等式，把下一条加法的输入直接换成 `%x`。`bump.opt.ll` 的函数体只剩：

```llvm
%add1 = add i32 %x, 3
ret i32 %add1
```

### 26.3 从 IR 到 CPU 能执行的字节

```bash
llc -O2 -stop-after=finalize-isel bump.opt.ll -o bump.mir
llc -O2 bump.opt.ll -o bump.s
llc -O2 -filetype=obj bump.opt.ll -o bump.o
llvm-objdump -d bump.o
```

前三条各自读取 `bump.opt.ll`。`llc -O2` 选后端优化级别，`-o` 指定产物；可以在三个不同的位置看同一个加三。

| 命令的区别 | 执行后能看到什么 |
|---|---|
| `-stop-after=finalize-isel` 在指令选择结束处停止 | `bump.mir` 的 `body:` 中有 `ADD32ri`，即 32 位寄存器加立即数。操作数里还能看到虚拟寄存器 `%0` |
| 默认输出汇编 | `bump.s` 中有 `leal 3(%rdi), %eax`。按本例的调用约定，第一个整数参数在 `%edi`，机器用 `%rdi` 作地址计算的基址，将低 32 位结果放到 `%eax` |
| `-filetype=obj` 直接输出目标文件 | `bump.o` 是二进制 ELF，代码节里是机器字节 |
| `llvm-objdump -d` 解码该目标文件的代码节 | `<bump>` 下的 `8d 47 03` 就是汇编中的那条 `leal`；取参数 4，寄存器里算出的结果是 7 |

这里 `leal` 只计算数值，括号中的表达式不会读取内存。

本次实验中，下列两行分别来自指令选择结束时的 MIR 和最终的反汇编。后续机器指令优化仍可改变操作码。

```text
%1:gr32 = ADD32ri %0, 3, implicit-def dead $eflags
8d 47 03    leal 0x3(%rdi), %eax
```

### 26.4 谁把调用接到实现上？

```bash
clang -O2 -c main.c -o main.o
llvm-nm main.o bump.o
llvm-readobj --relocations main.o
clang -fuse-ld=lld main.o bump.o -o demo
./demo
echo "$?"
```

| 步骤 | 选项、产物与可观察的结果 |
|---|---|
| 1. 编译调用方 | `-O2` 优化 `main.c`，`-c` 在链接前停止，`-o main.o` 指定目标文件。它含有 `main` 的代码，此时尚需外部的 `bump` |
| 2. 查符号 | `llvm-nm` 接受两个目标文件名，终端在 `main.o` 下显示 `U bump`（需要定义），在 `bump.o` 下显示 `T bump`（提供定义） |
| 3. 查重定位 | `--relocations` 列出链接器需修正的位置。本例在 `.rela.text` 下可看到 `R_X86_64_PLT32 bump`，对应 `main` 里的调用 |
| 4. 链接 | `-fuse-ld=lld` 让驱动把两个目标文件及启动文件等交给 LLD；`-o demo` 写出可运行的 ELF |
| 5. 执行 | `./demo` 运行当前目录中的程序，它没有打印语句。`bump(4u)` 返回 7，`main` 比较成功后返回 0 |
| 6. 看结果 | 紧接着执行 `echo "$?"`，终端打印 `0`。`$?` 是上一条命令的退出状态 |

想沿实验读源码，可以按观察到的第一处变化进入对应文件。

| 看到的变化 | 当前仓库的源码入口 |
|---|---|
| C 表达式变成 IR 算术指令 | `clang/lib/CodeGen/CGExprScalar.cpp` |
| 栈槽读写消失 | `llvm/lib/Transforms/Utils/Mem2Reg.cpp`（Pass 入口），`PromoteMemoryToRegister.cpp`（提升算法） |
| 加法被化简 | `llvm/lib/Transforms/InstCombine/InstCombineAddSub.cpp` |
| x86 指令出现 | `llvm/lib/Target/X86/X86ISelDAGToDAG.cpp` 及同目录的指令描述 |
| ELF 引用得到解析 | `lld/ELF/SymbolTable.cpp`、`lld/ELF/Relocations.cpp` |

继续阅读现有笔记：[LLVM 后端与自定义指令集](./LLVM后端与自定义指令集.md) · [LLD 实现机制](./lld-实现机制详解.md) · [Sanitizer 实现机制](./sanitizer-实现机制详解.md)

## 附录：LLD 的 ELF 链接源码笔记

### 原笔记调用关系图

先沿顶部虚线找出链接的几个阶段，再进入对应的子图。子图内有些箭头表示同一函数中的处理顺序，两端的函数未必直接互调。原图沿单文件入口 `elf::parseFile` 展开。跟读当前源码中的常规批量输入时，从 `parseFiles → doParseFiles → doParseFile` 进入。

```mermaid
graph TD
    lldMain[lldMain] --> elflink[[elf::link]]
    elflink -.-> LinkerDriverlinkerMain[[LinkerDriver::linkerMain]]
    LinkerDriverlinkerMain -.-> LinkerDriverlink[[LinkerDriver::link]]
    LinkerDriverlink -.-> elfparseFile[[elf::parseFile]]
    elfparseFile -.-> dopostparse[[do post parse work]]
    dopostparse -.-> reportDuplicate

    subgraph elf::link
        elflink --> ctx[CommonLinkerContext]
        ctx --> SymbolTable[[SymbolTable::SymbolTable]]
        SymbolTable --> getFilenameWithoutExe[[args::getFilenameWithoutExe]]
        getFilenameWithoutExe --> LinkerDriverlinkerMain
    end

    subgraph LinkerDriver::linkerMain
        LinkerDriverlinkerMain --> parser
        parser --> readConfigs
        readConfigs --> initLLVM
        initLLVM --> createFiles
        createFiles --> inferMachineType
        inferMachineType --> checkOptions
        checkOptions --> LinkerDriverlink
    end

    subgraph LinkerDriver::link
        LinkerDriverlink --> tryCreateFile
        tryCreateFile --> trace-symbol
        trace-symbol --> handleundefined[handle undefined symbol]
        handleundefined --> elfparseFile
        elfparseFile --> hasDynSymTab[deal dynamic symbol table]
        hasDynSymTab --> deallazysymbol[deal symbols defined lazily]
        deallazysymbol --> handleLibcall[handle libcall symbols]
        handleLibcall --> dopostparse
        dopostparse --> declareSymbols[declare linker script's symbols]
        declareSymbols --> excludeLibs
        excludeLibs --> addReservedSymbols
        addReservedSymbols --> scanVersionScript[Apply version scripts]
        scanVersionScript --> compileBitcodeFiles[[LTO]]
        compileBitcodeFiles --> processArmCmseSymbols
        processArmCmseSymbols --> redirectSymbols
        redirectSymbols --> replaceCommonSymbols[[replaceCommonSymbols]]
        replaceCommonSymbols --> aggregatesections[Aggregate sections]
        aggregatesections --> stripsections[Strip sections]
        stripsections --> writeDependencyFile
        writeDependencyFile --> assignsections[Assign sections]
        assignsections --> mergeinputsections[Merge/finalize input sections]
    end

    subgraph elf::parseFile
        elfparseFile --> doParseFile
        doParseFile --> parse[[parse]]
    end

    subgraph parse
        parse --> Handledependentlibraries[Handle dependent libraries]
        Handledependentlibraries --> addDependentLibrary
        addDependentLibrary --> initializeSymbols[[initializeSymbols]]
    end

    subgraph post parse work
        dopostparse --> initSectionsAndLocalSyms[[initSectionsAndLocalSyms]]
        initSectionsAndLocalSyms --> postParse[[postParse]]
    end

    subgraph init Sections And Local Syms
        initSectionsAndLocalSyms --> initializeSections[[initializeSections]]
        initializeSections --> initializeLocalSyms[initialize local symbols]
    end

    subgraph LTO
        compileBitcodeFiles --> compilebitcode[Compile bitcode files and replace bitcode symbols]
    end
```

### 原笔记类图

沿空心三角箭头可以找到基类。例如，普通目标文件对应的 `ObjFile` 继承自 `ELFFileBase`，后者又继承自 `InputFile`。原图和下表沿用当时记录的类名和类型。在当前源码中查找原图的 `LazyObject` 时请搜 `LazySymbol`。驱动和符号表由 ELF 专用的 `Ctx` 持有，当前字段类型见第 10.2 节。

```mermaid
classDiagram
    CommonLinkerContext ..> LinkerDriver
    CommonLinkerContext ..> SymbolTable

    Symbol --o SymbolTable
    Symbol --o InputFile

    Defined --|> Symbol
    Undefined --|> Symbol
    CommonSymbol --|> Symbol
    SharedSymbol --|> Symbol
    LazyObject --|> Symbol

    ELFFileBase --|> InputFile
    BitcodeFile --|> InputFile
    BinaryFile --|> InputFile
    ObjFile --|> ELFFileBase
    SharedFile --|> ELFFileBase

    class CommonLinkerContext {

    }

    class LinkerDriver {
        -std::unique_ptr~BitcodeCompiler~ lto
        -files
        +archiveFiles
        +linkerMain() void
        -createFiles() void
        -link() void
    }

    class SymbolTable {
        -symVector
        +insert() Symbol *
    }

    class Symbol {
        +InputFile *file
        +resolve(const Undefined &other) void
        +resolve(const CommonSymbol &other) void
        +resolve(const Defined &other) void
        +resolve(const LazyObject &other) void
        +resolve(const SharedSymbol &other) void
        +overwrite(Symbol &sym, Kind k) void
    }

    class Defined {
        +overwrite(Symbol &sym) void
    }

    class Undefined {
        +overwrite(Symbol &sym) void
    }

    class CommonSymbol {
        +overwrite(Symbol &sym) void
    }

    class SharedSymbol {
        +overwrite(Symbol &sym) void
    }

    class LazyObject {
        +overwrite(Symbol &sym) void
    }

    class InputFile {
        #symbols
        #uint32_t numSymbols
        #sections
    }

    class ELFFileBase {
        #const void *elfSyms
    }

    class BitcodeFile {

    }

    class BinaryFile {

    }

    class ObjFile {
        -ArrayRef~Elf_Word~ shndxTable
        +initSectionsAndLocalSyms() void
        -initializeSections() void
    }

    class SharedFile {

    }

    class Ctx {
        +LinkerDriver driver
    }
```

类图中的容器成员使用以下 C++ 类型。

| 成员 | 类型 |
|---|---|
| `LinkerDriver::files` | `std::vector<InputFile *>` |
| `LinkerDriver::archiveFiles` | `SmallVector<std::pair<StringRef, unsigned>, 0>` |
| `SymbolTable::symVector` | `SmallVector<Symbol *, 0>` |
| `InputFile::symbols` | `std::unique_ptr<Symbol *[]>` |
| `InputFile::sections` | `SmallVector<InputSectionBase *, 0>` |

### 原笔记源码走读

以下按原笔记的函数顺序保留摘录。开头的 `symtab = SymbolTable();` 是当时的记录，当前实现可从 `initContext` 中找 `ctx.symtab` 的初始化。读到 `postParse` 时可对照第 10.1 节的 `bump` 例子。只有通过相关条件判断的冲突才会进入 `ctx.duplicates`。

#### elf::link

完成初始化

##### 构建符号表 symtab

`symtab = SymbolTable();`

`symtab` 为全局符号表

#### LinkerDriver::linkerMain

构建 parser

处理 parser

#### LinkerDriver::link

##### Create output files

##### Handle --trace-symbol

`symtab.insert()`

##### Handle -u/--undefined before input files

`addUnusedUndefined()`

##### parseFile

Add symbols in File to the symbol table.

调用 `doParseFile()` ，对每类文件一一进行处理

* Binary file
* Lazy object file
* .so file
* LLVM bitcode file
* Regular object file

对 Binary File，调用 `BinaryFile::parse()`。为每个二进制文件创建相应符号（`symtab.addAndCheckDuplicate()`）。For each input file foo that is embedded to a result as a binary blob, we define _binary_foo_{start,end,size} symbols, so that user programs can access blobs by name.

对于 Regular object file，调用 `ObjFile<ELFT>::parse`

1. Read a section table
2. Handle dependent libraries and selection of section groups as these are not done in parallel
   1. Handle SHT_LLVM_DEPENDENT_LIBRARIES sh_type section
   2. Handle SHT_ARM_ATTRIBUTES sh_type section
   3. Handle SHT_GROUP sh_type section
3. Read a symbol table（`ObjFile<ELFT>::initializeSymbols`）
   1. Add global symbols to symtab
   2. Perform symbol resolution on non-local symbols
      1. Push back SHN_UNDEF symbols
      2. CommonSymbol（SHN_COMMON）
      3. Handle global defined symbols. Defined::section will be set in postParse
   3. Handle undefined symbols

###### `ObjFile<ELFT>::initializeSymbols`

`ArrayRef<Elf_Sym> eSyms = this->getELFSyms<ELFT>()`：获取 ELF section symbols

将全局符号放入全局符号表 `symtab`（Some entries have been filled by LazyObjFile）

若有重复定义，在 post parse 时，全局符号表中相关符号对应的文件一定会与文件的符号表中对应的文件不一致

调用 `resolve()` 刷新符号

##### post parse

Do post parse work like checking duplicate symbols.

对于 objectFiles

1. `ObjFile<ELFT>::initSectionsAndLocalSyms`
2. postParse

对于 bitcodeFiles

1. postParse

###### 初始化 sections and local symbols(`ObjFile<ELFT>::initSectionsAndLocalSyms`)

**`ObjFile<ELFT>::initializeSections`**

handle `-r`

handle SHF_LINK_ORDER sections

create SHT_REL[A] sections

**initialize local symbols**

new (symbols[i]) Undefined/Defined

###### postParse

This checks duplicate symbols and may do symbol property merge in the future.

遍历当前文件的符号，将符号放入 `ctx.duplicates` 中

1. 处理 STT_TLS symbol
2. 处理 non-COMMON defined symbol
3. 跳过未定义符号
4. 处理 Defined symbol
5. 跳过 STB_WEAK 符号
6. 符号重复定义

处理 Defined symbol

```cpp
if (sym.file == this) {
  cast<Defined>(sym).section = sec;
  continue;
}
```

跳过 STB_WEAK 符号

```cpp
if (sym.binding == STB_WEAK || binding == STB_WEAK)
  continue;
```

##### compileBitcodeFiles

Do link-time optimization.

##### replaceCommonSymbols

Replaces common symbols with defined symbols reside in .bss sections.

##### Aggregate sections

Aggregate all input sections into one place.

##### Strip sections

删除二进制文件中多余部分

### 原笔记待查问题

1. [ ] 梳理符号表的处理过程（主要在 parseFile？）
2. [ ] `getObjMsg` 的调用时刻，和 `initSectionsAndLocalSyms` 关系？（getObjMsg may be called before ObjFile::initSectionsAndLocalSyms where local symbols are initialized.）
3. [ ] ObjFile 类和其他类的关系
4. [ ] parallelForEach
5. [ ] STT_TLS
6. [ ] struct Ctx 和 CommonLinkerContext 的关系
7. [ ] SmallVector
8. [ ] StringRef
9. [ ] LTO
10. [ ] symbol 类型(common/...)
11. [ ] PLT / GOT
12. [ ] OutputSection
13. [ ] dyn_cast
