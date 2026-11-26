"""固定 2×2×2 矩阵乘加的数值示例，输入取可精确表示的小整数。"""


def reference(a, b, c):
    return [
        [c[i][j] + sum(a[i][k] * b[k][j] for k in range(len(b)))
         for j in range(2)]
        for i in range(2)
    ]


def mma_2x2x2(a_tile, b_tile, acc):
    """模拟从两个 2×2 输入块和原累加器得到新累加器。"""
    return [
        [acc[i][j] + a_tile[i][0] * b_tile[0][j]
         + a_tile[i][1] * b_tile[1][j] for j in range(2)]
        for i in range(2)
    ]


def run_tiles(a, b, c):
    acc = [row[:] for row in c]
    for k in range(0, len(b), 2):
        # 本例只有 K 维有尾块。越界的位置在本地填零。
        a_tile = [[row[t] if t < len(b) else 0 for t in (k, k + 1)]
                  for row in a]
        b_tile = [b[t] if t < len(b) else [0, 0] for t in (k, k + 1)]
        acc = mma_2x2x2(a_tile, b_tile, acc)
        print(f"K 从 {k} 开始：A块={a_tile} B块={b_tile} 累加器={acc}")
    return acc


if __name__ == "__main__":
    a = [[1, 2, 3], [4, 5, 6]]
    b = [[4, 1], [5, 2], [6, 3]]
    c = [[0, 0], [0, 0]]
    result = run_tiles(a, b, c)
    expected = reference(a, b, c)
    assert result == expected
    print(f"通用循环={expected}，两条路径一致")
