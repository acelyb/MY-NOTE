"""Trace torch.add to GPU code. See section 10 of the Triton handbook."""
import argparse
from pathlib import Path

import torch
import triton
import triton.language as tl
from triton.backends.compiler import GPUTarget
from triton.compiler import ASTSource


class Add(torch.nn.Module):
    def forward(self, x, y):
        return x + y


@triton.jit
def add_tile(x, y, z, n, BLOCK: tl.constexpr):
    i = tl.program_id(0) * BLOCK + tl.arange(0, BLOCK)
    valid = i < n
    a = tl.load(x + i, mask=valid, other=0.0)
    b = tl.load(y + i, mask=valid, other=0.0)
    tl.store(z + i, a + b, mask=valid)


def compile_example(out_dir):
    x = torch.arange(130, dtype=torch.float32)
    exported = torch.export.export(Add(), (x, torch.ones_like(x)))
    print(exported.graph)
    a, b, add, out = list(exported.graph.nodes)
    if (a.op != "placeholder" or b.op != "placeholder" or
            add.target != torch.ops.aten.add.Tensor or add.args != (a, b) or
            add.kwargs or out.op != "output" or out.args != ((add,),)):
        raise ValueError("This teaching lowering expects exactly z = x + y.")

    # This fixed example uses two contiguous FP32 inputs. Select the matching
    # tile kernel explicitly so it can be compiled without an active GPU.
    src = ASTSource(fn=add_tile,
                    signature={"x": "*fp32", "y": "*fp32", "z": "*fp32",
                               "n": "i32", "BLOCK": "constexpr"},
                    constexprs={"BLOCK": 128})
    kernel = triton.compile(src, target=GPUTarget("cuda", 80, 32),
                            options={"num_warps": 4})
    out_dir.mkdir(parents=True, exist_ok=True)
    for stage in ("ttir", "ttgir", "llir", "ptx", "cubin"):
        dest = out_dir / f"add.{stage}"
        data = kernel.asm[stage]
        if isinstance(data, bytes):
            dest.write_bytes(data)
        else:
            dest.write_text(data)
        print(dest)


def run_inductor():
    if not torch.cuda.is_available() or torch.version.cuda is None:
        raise RuntimeError("Use a supported NVIDIA GPU and CUDA build of PyTorch.")
    x = torch.arange(130, dtype=torch.float32, device="cuda")
    y = torch.ones_like(x)
    compiled = torch.compile(Add(), backend="inductor", fullgraph=True)
    actual = compiled(x, y)
    torch.testing.assert_close(actual, x + y)
    print("GPU result matches eager:", actual[-2:].tolist())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--gpu", action="store_true", help="run PyTorch Inductor on a CUDA GPU")
    parser.add_argument("--out", type=Path, default=Path("add_ir"))
    args = parser.parse_args()
    if args.gpu:
        run_inductor()
    else:
        compile_example(args.out)
