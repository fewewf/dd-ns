
#!/usr/bin/env python3
import os
import sys
import json
import time
import ipaddress
import urllib.request
import urllib.error

# ================= 配置 =================

CF_ZONE_ID = os.environ.get("CF_ZONE_ID", "").strip()
CF_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
CF_DOMAIN = os.environ.get("CF_DOMAIN", "").strip().lower().strip(".")

IP_FILE = "valid_ipsyd.txt"

PORTS = [443, 8443, 2083, 2087, 2053, 2096]

API_BASE = "https://api.cloudflare.com/client/v4"

# 每个 API 请求之间的延迟（秒），避免 80 条记录连续请求被 Cloudflare 限流卡住
REQUEST_DELAY = float(os.environ.get("CF_REQUEST_DELAY", "1.0"))
# 请求失败（限流/5xx/网络错误）时的最大重试次数
MAX_RETRIES = int(os.environ.get("CF_MAX_RETRIES", "3"))
# 重试等待时间（秒），每次重试按倍数递增
RETRY_DELAY = float(os.environ.get("CF_RETRY_DELAY", "3.0"))

# =========================================


def api_request(method, endpoint, data=None):
    url = API_BASE + endpoint

    for attempt in range(1, MAX_RETRIES + 1):
        headers = {
            "Authorization": f"Bearer {CF_API_TOKEN}",
            "Content-Type": "application/json"
        }

        body = json.dumps(data).encode("utf-8") if data is not None else None

        request = urllib.request.Request(
            url,
            data=body,
            headers=headers,
            method=method
        )

        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = json.loads(response.read().decode("utf-8"))

            if not result.get("success"):
                raise RuntimeError(
                    f"Cloudflare API error: {result.get('errors')}"
                )

            # 每个请求成功后等待，控制请求频率
            time.sleep(REQUEST_DELAY)
            return result

        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", errors="replace")

            # 限流（429）或服务端错误（5xx）时重试
            if e.code == 429 or e.code >= 500:
                if attempt < MAX_RETRIES:
                    wait = RETRY_DELAY * attempt
                    print(
                        f"  [!] HTTP {e.code}，{wait:.1f} 秒后重试 "
                        f"({attempt}/{MAX_RETRIES})"
                    )
                    time.sleep(wait)
                    continue

            raise RuntimeError(
                f"HTTP {e.code}: {error_body}"
            )

        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < MAX_RETRIES:
                wait = RETRY_DELAY * attempt
                print(
                    f"  [!] 网络错误: {e}，{wait:.1f} 秒后重试 "
                    f"({attempt}/{MAX_RETRIES})"
                )
                time.sleep(wait)
                continue
            raise RuntimeError(f"网络请求失败: {e}")


def load_ips():
    """读取 IP 文件，按照端口分类。"""

    if not os.path.isfile(IP_FILE):
        raise FileNotFoundError(f"找不到文件: {IP_FILE}")

    desired = {port: set() for port in PORTS}

    with open(IP_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()

            if not line:
                continue

            # 去掉节点备注
            node = line.split("#", 1)[0].strip()

            if ":" not in node:
                continue

            ip, port_text = node.rsplit(":", 1)

            try:
                port = int(port_text)
                if port not in PORTS:
                    continue

                # 当前使用 Cloudflare A 记录，只接受 IPv4
                address = ipaddress.ip_address(ip.strip())

                if address.version != 4:
                    continue

                desired[port].add(str(address))

            except ValueError:
                continue

    return desired


def get_dns_records(name):
    """获取指定域名的全部 A 记录，支持分页。"""

    records = []
    page = 1

    while True:
        result = api_request(
            "GET",
            f"/zones/{CF_ZONE_ID}/dns_records"
            f"?type=A&name={name}&per_page=100&page={page}"
        )

        records.extend(result.get("result", []))

        info = result.get("result_info", {})
        total_pages = info.get("total_pages", page)

        if page >= total_pages:
            break

        page += 1

    return records


def create_record(name, ip):
    """创建 DNS 记录，关闭小黄云。"""

    api_request(
        "POST",
        f"/zones/{CF_ZONE_ID}/dns_records",
        {
            "type": "A",
            "name": name,
            "content": ip,
            "ttl": 1,
            "proxied": False
        }
    )

    print(f"  [+] 创建 {name} -> {ip} (DNS Only)", flush=True)


def update_record(record_id, name, ip):
    """更新 DNS 记录，关闭小黄云。"""

    api_request(
        "PATCH",
        f"/zones/{CF_ZONE_ID}/dns_records/{record_id}",
        {
            "type": "A",
            "name": name,
            "content": ip,
            "ttl": 1,
            "proxied": False
        }
    )

    print(f"  [~] 更新 {name} -> {ip} (DNS Only)", flush=True)


def delete_record(record_id, name, ip):
    """删除过期 DNS 记录。"""

    api_request(
        "DELETE",
        f"/zones/{CF_ZONE_ID}/dns_records/{record_id}"
    )

    print(f"  [-] 删除 {name} -> {ip}", flush=True)


def sync_dns(port, ips):
    """同步一个端口对应的所有 DNS 记录。"""

    name = f"{port}.{CF_DOMAIN}"

    print(f"\n处理域名: {name}")
    print(f"目标 IP 数量: {len(ips)}")

    records = get_dns_records(name)

    # 仅处理该域名的 A 记录
    existing = {}

    for record in records:
        ip = record.get("content", "")
        existing.setdefault(ip, []).append(record)

    # 1. 删除不再存在于 IP 列表中的记录
    for ip, items in existing.items():
        if ip not in ips:
            for record in items:
                delete_record(
                    record["id"],
                    name,
                    ip
                )

    # 2. 创建或更新目标 IP
    for ip in sorted(ips):
        items = existing.get(ip, [])

        if not items:
            create_record(name, ip)
            continue

        # 保留一条相同 IP 记录
        keep = items[0]

        # 确保关闭 Cloudflare 代理
        if keep.get("proxied") is not False:
            update_record(keep["id"], name, ip)
        else:
            print(f"  [=] 无变化 {name} -> {ip}", flush=True)

        # 清理相同 IP 的重复记录
        for duplicate in items[1:]:
            delete_record(
                duplicate["id"],
                name,
                ip
            )


def main():
    if not CF_ZONE_ID or not CF_API_TOKEN or not CF_DOMAIN:
        raise RuntimeError(
            "缺少 CF_ZONE_ID、CLOUDFLARE_API_TOKEN 或 CF_DOMAIN"
        )

    print("=" * 50)
    print("Cloudflare DNS 自动同步")
    print(f"主域名: {CF_DOMAIN}")
    print("=" * 50)

    desired = load_ips()

    total = sum(len(ips) for ips in desired.values())

    print(f"\n读取到目标 IP 总数: {total}")

    for port in PORTS:
        sync_dns(port, desired[port])

    print("\n" + "=" * 50)
    print("Cloudflare DNS 同步完成！")
    print("=" * 50)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"\n同步失败: {e}", file=sys.stderr)
        sys.exit(1)
