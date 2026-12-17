# -*- coding: utf-8 -*-
"""
腾讯云 IM API 通用客户端
"""

import json
import random
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = build_opener(_NoRedirectHandler)

from .config import (
    DEFAULT_ADMIN_USER,
    DEFAULT_TIM_DOMAIN,
    load_config,
)
from .sig_util import gen_user_sig

_SAFE_TIM_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")
_SAFE_TIM_DOMAIN = re.compile(
    r"^(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+(?:tim\.qq\.com|im\.qcloud\.com)(?::443)?$",
    re.IGNORECASE,
)


def clean_tim_domain(domain: str | None) -> str:
    value = str(domain or DEFAULT_TIM_DOMAIN).strip()
    for prefix in ("https://", "http://"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):]
            break
    value = value.strip().rstrip("/")
    if not value or not _SAFE_TIM_DOMAIN.fullmatch(value):
        raise ValueError(f"非法的腾讯云 IM 域名配置: {domain!r}")
    return value


def validate_tim_path(service_name: str, command: str) -> tuple[str, str]:
    cmd = str(command or "").strip()
    svc = str(service_name or "").strip()
    if cmd.startswith("v4/"):
        cmd = cmd[3:]
    parts = cmd.split("/", 1)
    if len(parts) == 2:
        svc = parts[0]
        cmd = parts[1]
    if (
        not svc
        or not cmd
        or svc in {".", ".."}
        or cmd in {".", ".."}
        or not _SAFE_TIM_SEGMENT.fullmatch(svc)
        or not _SAFE_TIM_SEGMENT.fullmatch(cmd)
    ):
        raise ValueError(f"非法的腾讯云 IM 接口路径: {service_name}/{command}")
    return svc, cmd


class TimClient:
    def __init__(self, config=None):
        self._custom_config = config

    @property
    def config(self) -> dict:
        if self._custom_config is not None:
            return self._custom_config
        return load_config()

    def get_usersig(self) -> str:
        sdkappid = self.config.get("sdkappid")
        secret_key = self.config.get("secret_key")
        admin_user = self.config.get("admin_user", DEFAULT_ADMIN_USER)
        if not sdkappid or not secret_key:
            raise ValueError("SDKAppID 或 SecretKey 未配置，请先完善配置信息")
        return gen_user_sig(int(sdkappid), secret_key, admin_user)

    def invoke(self, service_name: str, command: str, payload: dict, timeout: int = 15) -> dict:
        """
        调用腾讯云 IM REST API
        URL: https://{domain}/v4/{service_name}/{command}?sdkappid=...&identifier=...&usersig=...&random=...&contenttype=json
        """
        sdkappid = self.config.get("sdkappid")
        admin_user = self.config.get("admin_user", DEFAULT_ADMIN_USER)
        domain = clean_tim_domain(self.config.get("domain", DEFAULT_TIM_DOMAIN))
        usersig = self.get_usersig()
        rand = random.randint(0, 4294967295)

        # 兼容归一化并拒绝路径注入/编码绕过
        svc, cmd = validate_tim_path(service_name, command)
        encoded_admin = quote(str(admin_user), safe="")

        url = (
            f"https://{domain}/v4/{svc}/{cmd}"
            f"?sdkappid={sdkappid}&identifier={encoded_admin}&usersig={quote(str(usersig), safe='')}&random={rand}&contenttype=json"
        )

        data_bytes = json.dumps(payload).encode("utf-8")
        req = Request(
            url,
            data=data_bytes,
            headers={"Content-Type": "application/json;charset=utf-8"},
            method="POST"
        )
        t_start = time.time()
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
                elapsed_ms = int((time.time() - t_start) * 1000)
                parsed = json.loads(body)
                parsed["_cost_ms"] = elapsed_ms
                return parsed
        except HTTPError as e:
            elapsed_ms = int((time.time() - t_start) * 1000)
            err_body = e.read().decode("utf-8", errors="ignore")
            return {
                "ActionStatus": "FAIL",
                "ErrorCode": e.code,
                "ErrorInfo": f"HTTP {e.code}: {err_body}",
                "_cost_ms": elapsed_ms
            }
        except URLError as e:
            elapsed_ms = int((time.time() - t_start) * 1000)
            return {
                "ActionStatus": "FAIL",
                "ErrorCode": -1,
                "ErrorInfo": f"网络连接失败: {e.reason}",
                "_cost_ms": elapsed_ms
            }
        except Exception as e:
            elapsed_ms = int((time.time() - t_start) * 1000)
            return {
                "ActionStatus": "FAIL",
                "ErrorCode": -2,
                "ErrorInfo": str(e),
                "_cost_ms": elapsed_ms
            }

    def test_connection(self) -> dict:
        """
        通过查询管理员自身的在线状态验证 SDKAppID、SecretKey 及网络连通性
        """
        admin_user = self.config.get("admin_user", "administrator")
        payload = {"To_Account": [admin_user]}
        res = self.invoke("openim", "querystate", payload, timeout=10)
        return res

    def __call__(self, api_path: str = "", payload: dict | None = None, timeout: int = 15) -> dict:
        """
        支持将 TimClient 实例直接作为快捷函数调用
        例如: tim_client(api_path="group_open_http_svc/get_appid_group_list", payload={...})
        """
        return self.invoke("", api_path, payload or {}, timeout=timeout)
