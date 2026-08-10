# -*- coding: utf-8 -*-
"""账号管理（离线兜底模式）。

正版微软登录已由 ms_auth.py 实现（PCL 同款设备码流），
本模块只负责在未登录正版账号时提供一个离线玩家身份。
"""

from utils import read_json


class MicrosoftAuth:
    def __init__(self, config_path="config.json"):
        self.config = read_json(config_path)
        self.client_id = self.config.get("ms_client_id", "")

    def authenticate(self):
        # 离线模式：返回默认玩家身份；正版登录请走 ms_auth.py 的设备码流程。
        return {"username": "Player", "access_token": "", "uuid": ""}
