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
