"""Cloud Server Recommendation Agent：云服务器选型的证据型研究 Agent。

核心不变量（任何改动都不能破坏）：
1. 没有 evidence 就没有结论。价格/规格结论必须能回溯到一条已保存的 Evidence，
   而 Evidence 的 quote 必须能在抓取到的页面原文里原样找到。
2. 公开标价 != 用户最终结算价。凡是需要登录才能确认的字段，一律走 notice 告知，
   不允许填进 list_price / promo_price。
3. 告知由代码生成，不由模型生成。模型只负责解释，不负责金额、库存、优惠资格。
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
