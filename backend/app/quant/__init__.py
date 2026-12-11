"""量化数学统计模型包 (纯 numpy 手写, 零新增第三方依赖)。

延续项目纪律 (见 app/backtest/stats_v2.py): 后端无 scipy/statsmodels/sklearn,
所有数学模型用 numpy 实现, 数值正确性由黄金参考向量单测锁定。

子模块 (按「核心闭环」分层):
- covariance: Ledoit-Wolf 协方差收缩 (组合配权的基础)
- markowitz : 均值-方差优化 (最小方差 / 风险厌恶 / 最大夏普)
- pca       : 主成分分析 (风险因子分解 + 协方差去噪)
- kelly     : 凯利准则 (fractional Kelly 仓位)
- garch     : GARCH(1,1) 条件波动率 (风险预算)
- gbm       : 几何布朗运动 (路径模拟 + VaR/CVaR)
- hmm       : 高斯隐马尔可夫模型 (市场状态识别)
- portfolio : 核心闭环编排器 (评分入池 → 配权 → 仓位 → 风险 → 回放)

衍生品与统计套利层 (第二阶段):
- bsm          : Black-Scholes-Merton 期权定价 + 希腊字母 + 隐含波动率
- copula       : Copula 尾部相关性 (t-copula 尾部相关系数 + 采样)
- cointegration: 协整检验 (ADF/Engle-Granger) + 配对交易统计套利
"""
