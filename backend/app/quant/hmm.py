"""高斯隐马尔可夫模型 (Gaussian HMM) — 纯 numpy 手写, 用于市场状态识别。

观测为收益率序列 O_t, 隐状态 S_t ∈ {1..K} (如 上涨/震荡/下跌), 每个状态对应
一个高斯发射分布 N(μ_k, σ²_k)。训练用 Baum-Welch (EM), 解码用 Viterbi。

数值口径: forward-backward 用 scaling (每步归一化) 防下溢; Viterbi 用 log-space。
发射概率初始化用观测分位数, 保证 EM 不从退化状态出发。
"""
from __future__ import annotations

import numpy as np

__all__ = ["fit_hmm", "viterbi", "predict_state", "state_posterior"]

_EPS = 1e-12


def _emission_probs(obs: np.ndarray, means: np.ndarray, vars_: np.ndarray) -> np.ndarray:
    """发射概率 b[t, k] = N(obs_t; means_k, vars_k)。"""
    obs = obs.reshape(-1, 1)
    return np.exp(-0.5 * (obs - means) ** 2 / vars_) / np.sqrt(2.0 * np.pi * vars_)


def _forward(startprob, transmat, b):
    n, k = b.shape
    alpha = np.zeros((n, k))
    scale = np.zeros(n)
    alpha[0] = startprob * b[0]
    scale[0] = alpha[0].sum()
    alpha[0] /= scale[0]
    for t in range(1, n):
        alpha[t] = (alpha[t - 1] @ transmat) * b[t]
        scale[t] = alpha[t].sum()
        alpha[t] /= scale[t]
    return alpha, scale


def _backward(transmat, b, scale):
    n, k = b.shape
    beta = np.zeros((n, k))
    beta[-1] = 1.0
    for t in range(n - 2, -1, -1):
        beta[t] = (transmat @ (b[t + 1] * beta[t + 1])) / max(scale[t + 1], _EPS)
    return beta


def fit_hmm(
    obs: np.ndarray,
    n_states: int = 3,
    n_iter: int = 60,
    *,
    seed: int | None = None,
    tol: float = 1e-6,
) -> dict:
    """Baum-Welch 拟合高斯 HMM。

    obs: 一维收益率序列。
    返回 {
      startprob_ (K,), transmat_ (K,K) [i→j], means_ (K,), vars_ (K,),
      n_states, loglik (最终对数似然), converged, n_iter,
    }
    """
    obs = np.asarray(obs, dtype=np.float64).ravel()
    n = obs.size
    k = int(n_states)
    if n < k * 5:
        raise ValueError(f"样本不足 (至少 {k*5} 个观测), 当前 {n}")
    rng = np.random.default_rng(seed)

    # 初始化: 均值用分位数, 方差用整体方差
    qs = np.linspace(0.0, 1.0, k + 2)[1:-1]
    means = np.quantile(obs, qs)
    vars_ = np.full(k, float(np.var(obs)))
    startprob = np.full(k, 1.0 / k)
    # 转移矩阵初始化: 对角偏好 (状态有持续性), 其余均分
    transmat = np.full((k, k), 1.0 / k)
    transmat = 0.5 * transmat + 0.5 * np.eye(k)

    loglik = -np.inf
    converged = False
    iters = 0
    for it in range(int(n_iter)):
        iters = it + 1
        # E-step
        b = _emission_probs(obs, means, vars_)
        alpha, scale = _forward(startprob, transmat, b)
        beta = _backward(transmat, b, scale)

        gamma = alpha * beta
        gamma_sum = gamma.sum(axis=1, keepdims=True)
        gamma = gamma / np.maximum(gamma_sum, _EPS)

        xi = np.zeros((n - 1, k, k))
        for t in range(n - 1):
            xi[t] = alpha[t, :, None] * transmat * b[t + 1, None, :] * beta[t + 1, None, :]
            s = xi[t].sum()
            xi[t] /= max(s, _EPS)

        # M-step
        startprob = gamma[0] / max(gamma[0].sum(), _EPS)
        gamma_num = gamma[:-1].sum(axis=0)
        transmat = xi.sum(axis=0) / np.maximum(gamma_num[:, None], _EPS)
        transmat = transmat / np.maximum(transmat.sum(axis=1, keepdims=True), _EPS)

        gamma_col = np.maximum(gamma.sum(axis=0), _EPS)
        means = (gamma * obs[:, None]).sum(axis=0) / gamma_col
        centered = (obs[:, None] - means) ** 2
        vars_ = np.maximum((gamma * centered).sum(axis=0) / gamma_col, _EPS)

        new_loglik = float(np.log(np.maximum(scale, _EPS)).sum())
        if abs(new_loglik - loglik) < tol:
            loglik = new_loglik
            converged = True
            break
        loglik = new_loglik

    # 按均值升序重排状态 (状态 1 = 最低收益状态), 便于语义解释
    order = np.argsort(means)
    means = means[order]
    vars_ = vars_[order]
    startprob = startprob[order]
    transmat = transmat[np.ix_(order, order)]

    return {
        "startprob_": startprob,
        "transmat_": transmat,
        "means_": means,
        "vars_": vars_,
        "n_states": k,
        "loglik": loglik,
        "converged": converged,
        "n_iter": iters,
    }


def viterbi(obs: np.ndarray, params: dict) -> tuple[np.ndarray, float]:
    """Viterbi 解码: 返回 (最可能状态序列 (0-based), 对数概率)。"""
    obs = np.asarray(obs, dtype=np.float64).ravel()
    n = obs.size
    k = int(params["n_states"])
    startprob = np.asarray(params["startprob_"], dtype=np.float64)
    transmat = np.asarray(params["transmat_"], dtype=np.float64)
    means = np.asarray(params["means_"], dtype=np.float64)
    vars_ = np.asarray(params["vars_"], dtype=np.float64)

    log_b = _emission_probs(obs, means, vars_)
    log_b = np.log(np.maximum(log_b, _EPS))
    log_start = np.log(np.maximum(startprob, _EPS))
    log_trans = np.log(np.maximum(transmat, _EPS))

    delta = np.zeros((n, k))
    psi = np.zeros((n, k), dtype=np.int64)
    delta[0] = log_start + log_b[0]
    for t in range(1, n):
        for j in range(k):
            tmp = delta[t - 1] + log_trans[:, j]
            psi[t, j] = int(np.argmax(tmp))
            delta[t, j] = float(tmp.max()) + log_b[t, j]

    states = np.zeros(n, dtype=np.int64)
    states[-1] = int(np.argmax(delta[-1]))
    logprob = float(delta[-1].max())
    for t in range(n - 2, -1, -1):
        states[t] = psi[t + 1, states[t + 1]]
    return states, logprob


def state_posterior(obs: np.ndarray, params: dict) -> np.ndarray:
    """逐时点状态后验 γ_t(k) (最后一行即当前状态概率)。"""
    obs = np.asarray(obs, dtype=np.float64).ravel()
    startprob = np.asarray(params["startprob_"], dtype=np.float64)
    transmat = np.asarray(params["transmat_"], dtype=np.float64)
    means = np.asarray(params["means_"], dtype=np.float64)
    vars_ = np.asarray(params["vars_"], dtype=np.float64)
    b = _emission_probs(obs, means, vars_)
    alpha, scale = _forward(startprob, transmat, b)
    beta = _backward(transmat, b, scale)
    gamma = alpha * beta
    gamma = gamma / np.maximum(gamma.sum(axis=1, keepdims=True), _EPS)
    return gamma


def predict_state(obs: np.ndarray, params: dict) -> int:
    """识别当前 (最后时点) 最可能状态 (0-based, 已按均值升序)。"""
    gamma = state_posterior(obs, params)
    return int(np.argmax(gamma[-1]))
