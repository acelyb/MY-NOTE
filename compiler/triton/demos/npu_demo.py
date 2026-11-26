"""在 Linux CPU 上把一个导出的 PyTorch 图编译为教学 NPU 命令并执行。"""

from collections import Counter
from dataclasses import dataclass

import torch


class MatmulRelu(torch.nn.Module):
    def forward(self, a, b):
        return torch.relu(a @ b)


@dataclass(frozen=True)
class Region:
    row: int
    col: int
    rows: int
    cols: int

    def view(self, tensor):
        return tensor[self.row:self.row + self.rows, self.col:self.col + self.cols]


@dataclass(frozen=True)
class Command:
    op: str
    region: Region | None = None


def compile_graph(program, tile, *, fuse_relu=True):
    # 先验证图的拓扑，再用图中输入的静态形状生成地址和循环。
    nodes = list(program.graph.nodes)
    supported_matmul = (torch.ops.aten.matmul.default, torch.ops.aten.mm.default)
    if [n.op for n in nodes] != ["placeholder", "placeholder", "call_function",
                                 "call_function", "output"]:
        raise ValueError("需要恰好两个输入和 MatMul → ReLU → 输出的直线图")
    a, b, mm, relu, out = nodes
    if (mm.target not in supported_matmul or mm.args != (a, b)
            or relu.target != torch.ops.aten.relu.default or relu.args != (mm,)
            or out.args != ((relu,),)):
        raise ValueError("仅支持输出 ReLU(A @ B) 的图")

    inputs = [node.meta["val"] for node in (a, b)]
    if any(t.ndim != 2 or t.dtype != torch.float32 or not t.is_contiguous() for t in inputs):
        raise ValueError("需要连续的二维 FP32 输入")
    (m, k), (kb, n) = [t.shape for t in inputs]
    if tile <= 0 or min(m, k, n) <= 0 or kb != k:
        raise ValueError("需要正的静态尺寸，且两个输入的 K 维必须相等")

    commands = []
    relu_pass = []
    for i in range(0, m, tile):
        for j in range(0, n, tile):
            rows, cols = min(tile, m - i), min(tile, n - j)
            commands.append(Command("CLEAR"))
            for p in range(0, k, tile):
                depth = min(tile, k - p)
                commands.append(Command("LD_A", Region(i, p, rows, depth)))
                commands.append(Command("LD_B", Region(p, j, depth, cols)))
                commands.append(Command("MMA"))
            region = Region(i, j, rows, cols)
            if fuse_relu:
                commands.append(Command("RELU"))
            else:
                # 矩阵乘法先写满外存 C，再单独读回各块，原地做 ReLU。
                relu_pass.extend([Command("LD_C", region), Command("RELU"),
                                  Command("ST_C", region)])
            commands.append(Command("ST_C", region))
    return commands + relu_pass


def simulate(commands, a, b, tile):
    # 固定三个 SRAM 槽。外存二维搬运按有效矩形执行，保留原张量的行步幅。
    buf_a, buf_b, acc = [torch.empty((tile, tile), dtype=torch.float32) for _ in range(3)]
    c = torch.full((a.shape[0], b.shape[1]), float("nan"))
    dma_bytes = 0
    for cmd in commands:
        r = cmd.region
        if cmd.op in ("LD_A", "LD_B"):
            src, dst = (a, buf_a) if cmd.op == "LD_A" else (b, buf_b)
            dst.zero_()
            dst[:r.rows, :r.cols].copy_(r.view(src))
        elif cmd.op == "LD_C":
            acc.zero_()
            acc[:r.rows, :r.cols].copy_(r.view(c))
        elif cmd.op == "CLEAR":
            acc.zero_()
        elif cmd.op == "MMA":
            acc.add_(buf_a @ buf_b)
        elif cmd.op == "RELU":
            acc.relu_()
        elif cmd.op == "ST_C":
            r.view(c).copy_(acc[:r.rows, :r.cols])
        else:
            raise ValueError(f"未知命令 {cmd.op}")
        if r is not None:
            dma_bytes += r.rows * r.cols * a.element_size()
    return c, dma_bytes


def demo(m, k, n, tile=4):
    # 小整数可精确表示为 FP32，便于把分块错误与浮点舍入差异区分开。
    a = torch.randint(-3, 4, (m, k)).float()
    b = torch.randint(-3, 4, (k, n)).float()
    model = MatmulRelu()
    program = torch.export.export(model, (a, b))
    commands = compile_graph(program, tile)
    actual, dma_bytes = simulate(commands, a, b, tile)
    torch.testing.assert_close(actual, model(a, b), rtol=0, atol=0)
    counts = Counter(cmd.op for cmd in commands)
    print(f"{m}x{k} @ {k}x{n}: {len(commands)} commands, "
          f"{counts['MMA']} MMA, {dma_bytes} DMA bytes, OK")


if __name__ == "__main__":
    torch.manual_seed(0)
    for shape in [(1, 1, 1), (4, 4, 4), (3, 5, 6), (7, 9, 5)]:
        demo(*shape)
