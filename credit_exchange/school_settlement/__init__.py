"""校际实验材料费结算（Python + SQLite，零第三方依赖）。

分层与 ``credit_exchange`` 保持一致：

* ``db``        SQLite schema 与连接（外键、WAL）
* ``security``  HMAC 签名、规范化 JSON、时间/随机 ID
* ``settle``    纯函数：月份运算、净额、FIFO 核销、LIFO 退汇倒扣（无 IO）
* ``services``  全部业务规则、事务、幂等与权限校验
* ``httpapp``   http.server 路由、鉴权、重放防护（薄 HTTP 层）
* ``server``    服务启动入口
* ``client``    自动签名的命令行客户端
* ``seed``      两校身份与合作关系的本地例子

金额一律以正整数「分」存储。
"""

__version__ = "1.0.0"
