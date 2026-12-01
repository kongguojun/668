# -*- coding: utf-8 -*-
"""
dnsfallback —— OK影视 spider 用的 DNS 兜底模块

问题：本机 DNS（路由器 192.168.1.1）被劫持/污染，很多站点被解析到
      Twitter/Meta 等无关 IP（31.13.x / 157.240.x / 108.160.x ...），
      导致连接超时，站点看起来"挂了"。

解决：用 DoH（DNS over HTTPS）解析真实 IP。注意 DoH 服务器本身也要用
      【固定 IP + SNI】连接，否则解析 DoH 域名时同样会被污染。
      解析结果写入 socket.getaddrinfo，Host 头与 TLS SNI 仍由调用方正常设置。

用法（在 spider 里）：
    from dnsfallback import patch_dns, resolve
    patch_dns()                       # 启用兜底（对指定域名生效）
    # 或
    ip = resolve('example.com')       # 手动取真实 IP

运行环境：OK影视 / TVBox 的 Python 沙箱里 dnsfallback.py 与 spider 同目录。
"""

import socket
import ssl
import struct

__all__ = ['patch_dns', 'patch_dns_multi', 'resolve', 'add_host', 'DOH_SERVERS']

# (固定IP, SNI/Host 名) —— 必须是国内可达的 DoH，且用 IP 直连以免自身被污染
DOH_SERVERS = [
    ('223.5.5.5', 'dns.alidns.com'),
    ('223.6.6.6', 'dns.alidns.com'),
    ('1.12.12.12', 'doh.pub'),
    ('120.53.53.53', 'doh.pub'),
]

# 已知被污染的 IP 段（Twitter / Meta / 常见 GFW 黑洞）
POLLUTED_PREFIX = (
    '31.13.', '157.240.', '69.171.', '74.86.', '173.252.', '179.60.',
    '185.60.', '108.160.', '199.59.', '199.96.', '202.160.', '128.242.',
    '128.121.', '128.177.', '162.220.', '66.220.', '69.30.', '204.79.',
    '208.43.', '103.252.', '103.97.', '96.44.', '52.58.', '75.126.',
    '118.193.', '104.244.', '104.23.', '162.125.', '157.240.', '207.240.',
)

# host -> [真实 IP]
_REAL_IP = {}
_PATCHED = False
_ORIG_GAI = None
_ROUND_ROBIN = {}


def _build_query(host, qid=0x1234):
    hdr = struct.pack('>HHHHHH', qid, 0x0100, 1, 0, 0, 0)
    q = b''
    for p in host.split('.'):
        q += bytes([len(p)]) + p.encode()
    return hdr + q + b'\x00\x00\x01\x00\x01'


def _parse_a(data):
    """从 DNS 应答中提取 A 记录"""
    if len(data) < 12:
        return []
    try:
        qd, an = struct.unpack_from('>HH', data, 4)
    except struct.error:
        return []
    off = 12
    for _ in range(qd):
        if off >= len(data):
            return []
        while data[off] != 0:
            off += data[off] + 1
        off += 5
    ips = []
    for _ in range(an):
        if off + 12 > len(data):
            break
        if struct.unpack_from('>H', data, off)[0] == 0xC00C:
            off += 2
        else:
            if off >= len(data):
                break
            while data[off] != 0:
                off += data[off] + 1
            off += 5
        try:
            rtype, _cls, _ttl, rdlen = struct.unpack_from('>HHIH', data, off)
        except struct.error:
            break
        off += 10
        if rtype == 1 and rdlen == 4 and off + 4 <= len(data):
            ips.append(socket.inet_ntoa(data[off:off + 4]))
        off += rdlen
    return ips


def _doh_query(server_ip, sni, host, timeout=6.0):
    """用固定 IP 连 DoH 服务器，取回真实解析"""
    try:
        s = socket.create_connection((server_ip, 443), timeout=timeout)
    except Exception:
        return []
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        s = ctx.wrap_socket(s, server_hostname=sni)
        body = _build_query(host)
        req = ("POST /dns-query HTTP/1.1\r\nHost: %s\r\n"
               "Accept: application/dns-message\r\n"
               "Content-Type: application/dns-message\r\n"
               "Content-Length: %d\r\nConnection: close\r\n\r\n" % (sni, len(body)))
        s.sendall(req.encode('utf-8') + body)
        buf = b''
        while len(buf) < 8192:
            try:
                chunk = s.recv(8192)
            except Exception:
                break
            if not chunk:
                break
            buf += chunk
        idx = buf.find(b'\r\n\r\n')
        if idx < 0:
            return []
        return _parse_a(buf[idx + 4:])
    except Exception:
        return []
    finally:
        try:
            s.close()
        except Exception:
            pass


def _is_polluted(ip):
    return ip.startswith(POLLUTED_PREFIX)


def resolve(host, timeout=6.0):
    """解析 host 的真实 IP 列表（已剔除被污染段）"""
    if host in _REAL_IP:
        return _REAL_IP[host]
    ips = []
    for server_ip, sni in DOH_SERVERS:
        for ip in _doh_query(server_ip, sni, host, timeout):
            if ip not in ips:
                ips.append(ip)
    clean = [ip for ip in ips if not _is_polluted(ip)]
    if not clean and ips:
        clean = ips[:1]
    _REAL_IP[host] = clean
    return clean


def add_host(host, ip=None):
    """手动指定 host -> IP（绕过解析）"""
    if ip:
        _REAL_IP[host] = [ip] if isinstance(ip, str) else list(ip)
    else:
        _REAL_IP.pop(host, None)


def patch_dns(hosts=None):
    """
    启用 DNS 兜底。
    hosts 为 None 时，对所有被污染的解析结果自动回退到 DoH 真实 IP。
    """
    global _PATCHED, _ORIG_GAI
    if _PATCHED:
        return
    _ORIG_GAI = socket.getaddrinfo

    def _gai(host, port, family=0, type=0, proto=0, flags=0):
        if host and not isinstance(host, int):
            try:
                if hosts is None or host in hosts:
                    if host not in _REAL_IP:
                        # 先用系统解析看看是不是被污染
                        try:
                            sys_ips = socket.gethostbyname_ex(host)[2]
                        except Exception:
                            sys_ips = []
                        if not sys_ips or any(_is_polluted(ip) for ip in sys_ips):
                            resolve(host)
                    if _REAL_IP.get(host):
                        ip = _REAL_IP[host][0]
                        return _ORIG_GAI(ip, port, family, socket.SOCK_STREAM,
                                         socket.IPPROTO_TCP, 0)
            except Exception:
                pass
        return _ORIG_GAI(host, port, family, type, proto, flags)

    socket.getaddrinfo = _gai
    _PATCHED = True


def patch_dns_multi(hosts=None):
    """
    启用 DNS 兜底（多 IP 容错）。
    同一个 host 的多个候选 IP 会轮换使用：某个 IP 不通时自动换下一个，
    解决 Cloudflare 多 IP 轮询导致的偶发连接失败。
    """
    global _PATCHED, _ORIG_GAI, _ROUND_ROBIN
    if _PATCHED and _ORIG_GAI is not None:
        return
    _ORIG_GAI = socket.getaddrinfo
    _ROUND_ROBIN = {}

    def _gai(host, port, family=0, type=0, proto=0, flags=0):
        if host and not isinstance(host, int):
            try:
                if hosts is None or host in hosts:
                    if host not in _REAL_IP:
                        try:
                            sys_ips = socket.gethostbyname_ex(host)[2]
                        except Exception:
                            sys_ips = []
                        if not sys_ips or any(_is_polluted(ip) for ip in sys_ips):
                            resolve(host)
                    cand = _REAL_IP.get(host)
                    if cand:
                        n = _ROUND_ROBIN.get(host, 0)
                        ip = cand[n % len(cand)]
                        _ROUND_ROBIN[host] = n + 1
                        return _ORIG_GAI(ip, port, family, socket.SOCK_STREAM,
                                         socket.IPPROTO_TCP, 0)
            except Exception:
                pass
        return _ORIG_GAI(host, port, family, type, proto, flags)

    socket.getaddrinfo = _gai
    _PATCHED = True


def unpatch_dns():
    global _PATCHED
    if _PATCHED and _ORIG_GAI is not None:
        socket.getaddrinfo = _ORIG_GAI
        _PATCHED = False
