"""Read-only HTTPS probes, separate from startup, login and readiness checks."""
import base64
import os
import socket
import ssl
from http.client import HTTPException, HTTPSConnection
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment


HOSTS = ("login.dingtalk.com", "api.dingtalk.com", "mcp.dingtalk.com")


def _proxy(host: str) -> str:
    proxies = getproxies_environment()
    bypass = os.environ.get("DWS_NO_PROXY", proxies.get("no", ""))
    if proxy_bypass_environment(host, {"no": bypass}):
        return ""
    proxy = os.environ.get("DWS_PROXY", "").strip()
    if proxy == "direct":
        return ""
    return proxies.get("https", "") if proxy in ("", "auto") else proxy


def _probe(host: str, proxy: str) -> int:
    # CONNECT tunnels only. Never send credentials to a proxy with an unsupported scheme.
    if proxy:
        address = urlsplit(proxy)
        if address.scheme != "http" or not address.hostname:
            raise ValueError("unsupported proxy")
        headers = {}
        if address.username is not None:
            userpass = unquote(address.username) + ":" + unquote(address.password or "")
            headers["Proxy-Authorization"] = "Basic " + base64.b64encode(userpass.encode()).decode("ascii")
        conn = HTTPSConnection(address.hostname, address.port or 80, timeout=5)
        conn.set_tunnel(host, 443, headers)
    else:
        conn = HTTPSConnection(host, 443, timeout=5)
    try:
        # HTTPSConnection verifies the destination certificate, including behind a proxy.
        # Do not follow redirects, read a body, send cookies or attach an employee token.
        conn.request("HEAD", "/", headers={"Connection": "close"})
        with conn.getresponse() as response:
            return response.status
    finally:
        conn.close()


def check_network() -> bool:
    ok = True
    for host in HOSTS:
        proxy = _proxy(host)
        route = "代理" if proxy else "直连"
        try:
            status = _probe(host, proxy)
        except ValueError:
            reason = "代理配置无效或不受支持，检查命令仅支持 HTTP CONNECT 代理"
        except socket.gaierror:
            reason = "代理域名解析失败" if proxy else "域名解析失败"
        except ssl.SSLError:
            reason = "TLS 握手或证书校验失败"
        except TimeoutError:
            reason = "连接或响应超时"
        except (HTTPException, OSError):
            reason = "代理或隧道连接失败" if proxy else "连接失败或响应无效"
        else:
            if 200 <= status < 400 or status in (400, 401, 403, 404, 405):
                print(f"{host}（{route}）HTTPS 可达，HTTP {status}")
                continue
            reason = f"HTTP {status}，请检查网关或上游服务"
        # Never log raw errors, URLs, headers or proxy credentials.
        print(f"{host}（{route}）检查失败，{reason}")
        ok = False
    print("仅检查网络和 HTTPS 响应，员工授权、文件下载和归档须另行验证。")
    return ok
