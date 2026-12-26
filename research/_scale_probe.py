# Copyright https://aquantai.hongsu.top/

"""一次性探针：用全尺寸随机面板量排名 / IC 的耗时与内存（不读缓存、不联网）。

全量取数要跑十几个小时，等它跑完才发现"排名这一步要两小时"是不可接受的。
所以先用 3,886 × 4,944 的随机矩阵把重活量一遍，跑完即可删除。
"""

from __future__ import annotations

import ctypes
import time

import numpy as np
import pandas as pd

import config
import evaluate

N_DAYS, N_CODES = 3886, 4944


class _PMC(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]


def rss_mb() -> float:
    """Windows 下没有 resource 模块，直接问内核要峰值工作集。

    GetCurrentProcess 的返回必须声明成 c_void_p：默认 restype 是 c_int，
    句柄被截断后调用仍然"成功"返回 0 字节——上一步量出来全是 0 就是这个坑。
    """
    pmc = _PMC()
    pmc.cb = ctypes.sizeof(_PMC)
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    fn = ctypes.windll.psapi.GetProcessMemoryInfo
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PMC), ctypes.c_ulong]
    fn(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    return pmc.PeakWorkingSetSize / 2**20


def main() -> None:
    rng = np.random.default_rng(7)
    idx = pd.bdate_range("2010-01-04", periods=N_DAYS)
    cols = pd.Index([f"{600000 + i:06d}" for i in range(N_CODES)])
    print(f"面板 {N_DAYS} × {N_CODES}，单矩阵 {N_DAYS * N_CODES * 8 / 2**20:.0f} MB")

    score = pd.DataFrame(rng.normal(size=(N_DAYS, N_CODES)), index=idx, columns=cols)
    eligible = pd.DataFrame(True, index=idx, columns=cols)  # 全可交易 = 最坏情况
    fwd = pd.DataFrame(rng.normal(size=(N_DAYS, N_CODES)), index=idx, columns=cols)

    t = time.time()
    rank = evaluate.rank_matrix(score, eligible)
    print(f"rank_matrix  {time.time() - t:6.1f}s  rss {rss_mb():.0f} MB")

    t = time.time()
    ic_p = evaluate.ic_series(rank, fwd, method="pearson")
    print(f"ic pearson   {time.time() - t:6.1f}s  rss {rss_mb():.0f} MB  n={len(ic_p)}")

    t = time.time()
    ic_s = evaluate.ic_series(rank, fwd, method="spearman")
    print(f"ic spearman  {time.time() - t:6.1f}s  rss {rss_mb():.0f} MB")

    t = time.time()
    corr = evaluate.factor_corr({"A": rank, "B": rank}, eligible)
    print(f"factor_corr  {time.time() - t:6.1f}s  rss {rss_mb():.0f} MB  shape={corr.shape}")

    t = time.time()
    res = evaluate.simulate(rank, score, record_trades=True)
    print(f"simulate     {time.time() - t:6.1f}s  rss {rss_mb():.0f} MB  笔数={res['trades']}")

    t = time.time()
    rr = evaluate.random_ranks(eligible, config.RANDOM_SEED)
    print(f"random_ranks {time.time() - t:6.1f}s  rss {rss_mb():.0f} MB")

    t = time.time()
    evaluate.shuffle_scores(score, config.RANDOM_SEED)
    print(f"shuffle      {time.time() - t:6.1f}s  rss {rss_mb():.0f} MB")


if __name__ == "__main__":
    main()
