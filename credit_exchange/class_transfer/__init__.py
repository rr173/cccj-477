"""成组调班后端：接收校实验课场次登记、初始名单、跨原校审批与整组兑现。

与 ``credit_exchange`` / ``school_settlement`` 并列的独立子包，同样是
Python 3.11 + SQLite + 标准库、HMAC-SHA256 签名鉴权、业务操作号幂等。
"""

__version__ = "1.0.0"
