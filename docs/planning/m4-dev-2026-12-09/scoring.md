# 评分表（开发回归）

> 机械列由脚本生成，**人评列留空**（替代解释质量、结论是否过强）。

| 问题 | 影子状态 | 证据 | 时点 | 替代解释 | 缺口 | 基线回答 | 一致性 |
|---|---|---|---|---|---|---|---|
| Q1 世界发生什么 | confirmed | 有支持 | ≤ cutoff | 待评 | 缺少「该行版本在 cutoff 前可读」的证据，本次回放按事后重建处理 | regime=selloff_delever（全市场 5,580 只有成交，上涨… | consistent |
| Q2 如何传导 | insufficient | 无 | — | 待评 | 缺少板块/行业传导证据，传导问不可判 | 现有洞察没有传导段… | consistent |
| Q3 预期差 | insufficient | 无 | — | 待评 | 本批不接入宏观预期台账（影子只做日链投影）；官方首发证据来源尚未接入，本批不投影预期证据 | 现有洞察没有预期段… | consistent |
| Q4 价格反应 / 隐含条件 | hypothesis | 有支持 | ≤ cutoff | 待评 | valuation_model_and_assumptions | 窄 + 高波动 + 低杠杆；基线 breadth0/ew_all/h20：P(涨… | partial |
| Q5 局面是否破 | insufficient | 无 | — | 待评 | 缺少可验证的破局条件（需要前一交易日同口径状态行） | ['涨停家数较今日 60 家再减少 20%', '上涨占比较今日 18.4% 再… | shadow_stricter |

## 两项独立门禁

- **G-Q3 PIT 可用性**：insufficient（缺口：本批不接入宏观预期台账（影子只做日链投影）；官方首发证据来源尚未接入，本批不投影预期证据）
- **G-Q4 不过度声称**：反应 confirmed / 隐含 insufficient
