"""端到端测试包。

``tests/e2e`` 下的用例会把 **HIS → 4-Agent 流水线 → 浏览器 4 栏 → 病案首页
库 POST** 整条链路真跑一遍。外部系统用 ``tests/e2e/conftest.py`` 里的 mock
服务器顶替。
"""
