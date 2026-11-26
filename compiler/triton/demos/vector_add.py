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
