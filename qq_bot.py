"""QQ 官方机器人。仅处理私聊绑定，不自动回复，不读取群聊内容。"""
import json
import os
import re
import time
import secrets
from pathlib import Path
from urllib.request import Request, urlopen

CONFIG = Path.home() / ".config" / "cs2-market"


def api(path, token=None, body=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "QQBot " + token
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = Request("https://api.bot.qq.com" + path, data, headers)
    with urlopen(req, timeout=15) as res:
        return json.load(res)


def access():
    settings = json.loads((CONFIG / "qq.json").read_text(encoding="utf8"))
    return api("/app/getAppAccessToken", body=settings)


def bind(event, root):
    if event.get("t") != "C2C_MESSAGE_CREATE":
        return
    pair, owner = root / "pair", root / "owner"
    if owner.exists() or not pair.exists() or time.time() - pair.stat().st_mtime > 3600:
        return
    data = event.get("d") or {}
    code = re.fullmatch(r"绑定\s*([0-9]{8})", (data.get("content") or "").strip())
    user = (data.get("author") or {}).get("user_openid", "")
    if (code and re.fullmatch("[a-zA-Z0-9_-]+", user)
            and secrets.compare_digest(code[1], pair.read_text().strip())):
        with owner.open("x") as out:
            out.write(user)
        pair.unlink()
        print("已绑定唯一私聊接收者", flush=True)


def send(token, text, root):
    owner = root / "owner"
    if not (root / "broadcast.enabled").exists() or not owner.is_file():
        return False
    target = owner.read_text().strip()
    if not re.fullmatch("[a-zA-Z0-9_-]+", target):
        raise ValueError("接收者配置错误")
    result = api(f"/v2/users/{target}/messages", token, {"msg_type": 0, "content": text})
    if not result.get("id"):
        raise RuntimeError("QQ 未返回消息回执")
    return True


def listen():
    from websockets.sync.client import connect

    auth = access()
    token = auth["access_token"]
    expires = time.monotonic() + max(60, int(auth["expires_in"]) - 120)
    gateway = api("/gateway", token)["url"]
    if not gateway.startswith("wss://"):
        raise ValueError("无效网关")
    with connect(gateway, open_timeout=15, close_timeout=5) as ws:
        hello = json.loads(ws.recv(timeout=15))
        interval = hello["d"]["heartbeat_interval"] / 1000
        ws.send(json.dumps({"op": 2, "d": {"token": "QQBot " + token,
                                          "intents": 1 << 25, "shard": [0, 1]}}))
        seq = None
        due = time.monotonic() + interval
        ack = True
        while time.monotonic() < expires:
            wait = due - time.monotonic()
            if wait <= 0:
                if not ack:
                    raise TimeoutError("心跳超时")
                ws.send(json.dumps({"op": 1, "d": seq}))
                ack = False
                due = time.monotonic() + interval
                continue
            try:
                event = json.loads(ws.recv(timeout=wait))
            except TimeoutError:
                continue
            if event.get("s") is not None:
                seq = event["s"]
            if event["op"] in (7, 9):
                raise RuntimeError("网关要求重新连接")
            if event["op"] == 11:
                ack = True
            elif event.get("t") == "READY":
                print("QQ 网关已就绪，仅接受私聊绑定", flush=True)
            elif event["op"] == 0:
                bind(event, CONFIG)


if __name__ == "__main__":
    os.umask(0o077)
    while True:
        try:
            listen()
        except Exception as exc:
            print("连接中断", type(exc).__name__, getattr(exc, "code", ""), flush=True)
            time.sleep(30)
