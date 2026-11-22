"""端到端验证「按需下载」接口：启动/进度/并发保护/取消。

由外层 shell 先拉起服务，本脚本只发 HTTP 请求。
"""
import json
import time
import urllib.error
import urllib.request

B = "http://127.0.0.1:8090/api/v1/map/download"


def call(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        B + path, data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data is not None else "GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


def wait_done(tag, limit=90):
    t0 = time.time()
    last = None
    while time.time() - t0 < limit:
        _, st = call("/status")
        line = f'{st["state"]} {st["done"]}/{st["total"]}'
        if line != last:
            print(f'  [{tag}] {line} rate={st.get("rate")} eta={st.get("eta_sec")}s')
            last = line
        if st["state"] != "running":
            print(f'  [{tag}] 结束 -> {st["state"]}: {st["message"]}')
            return st
        time.sleep(1)
    print(f"  [{tag}] 超时")
    return None


print("① 估算（青岛 5km z14-17）")
code, p = call("/plan", {"lat": 36.0671, "lon": 120.3826, "radius_km": 5,
                         "zoom_min": 14, "zoom_max": 17})
print(f"   HTTP {code} {p['total']} 张 {p['est_bytes']/1048576:.1f} MB 预计 {p['est_sec']}s")

print("② 启动（宝鸡 2km z16-17）")
code, st = call("/start", {"lat": 34.36, "lon": 107.24, "radius_km": 2,
                           "zoom_min": 16, "zoom_max": 17})
print(f"   HTTP {code} state={st['state']} total={st['total']}")

print("③ 立刻再启一个（应被拒）")
code, err = call("/start", {"lat": 34.36, "lon": 107.24, "radius_km": 2,
                            "zoom_min": 14, "zoom_max": 15})
print(f"   HTTP {code} detail={err.get('detail')}")

print("④ 等它跑完")
wait_done("job1")

print("⑤ 起一个大任务，1 秒后取消")
code, st = call("/start", {"lat": 30.5, "lon": 114.3, "radius_km": 8,
                           "zoom_min": 12, "zoom_max": 17})
print(f"   HTTP {code} total={st['total']}")
time.sleep(1.2)
code, st = call("/cancel", {})
print(f"   取消请求 HTTP {code} state={st['state']}")
wait_done("job2", limit=30)

print("⑥ 再查一次状态（应为非 running）")
code, st = call("/status")
print(f"   HTTP {code} state={st['state']} done={st['done']} ok={st['ok']}")
