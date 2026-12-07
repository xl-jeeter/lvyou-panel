"""Lawnet Device Panel - 绿微设备群控管理系统"""

import asyncio
import hashlib
import hmac
import base64
import json
import logging
import os
import secrets
import re
import sqlite3
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

import aiohttp
from fastapi import FastAPI, HTTPException, Query, Request, Depends
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.database import init_db, get_db, db_connection
from app import recording

# ── Logging ────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("lvyou-panel")

# ── Timezone ───────────────────────────────────────────────────
CST = timezone(timedelta(hours=8))

# ── Global aiohttp session (reuse connections) ─────────────────
_http_session: aiohttp.ClientSession | None = None

async def get_http_session() -> aiohttp.ClientSession:
    global _http_session
    if _http_session is None or _http_session.closed:
        _http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=10),
            connector=aiohttp.TCPConnector(limit=20, ttl_dns_cache=300),
        )
    return _http_session

# ── Token calc ──────────────────────────────────────────────────
def calc_token(password: str) -> str:
    return hashlib.md5(f"admin|{password}".encode()).hexdigest()


def _fmt_ts(ts) -> str:
    """Format a unix timestamp for display; fall back to 'now' on bad values."""
    try:
        return datetime.fromtimestamp(int(ts), tz=CST).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return datetime.now(tz=CST).strftime("%Y-%m-%d %H:%M:%S")


def _to_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ── DingTalk signing (shared logic) ─────────────────────────────
def _sign_dingtalk_webhook(webhook_url: str, secret: str) -> str:
    """Add timestamp + HMAC signature to DingTalk webhook URL."""
    if not secret:
        return webhook_url
    timestamp = str(round(time.time() * 1000))
    sign_string = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(secret.encode("utf-8"), sign_string.encode("utf-8"), digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote(base64.b64encode(hmac_code))
    return f"{webhook_url}&timestamp={timestamp}&sign={sign}"


# ── Device communication ────────────────────────────────────────
async def device_call(ip: str, token: str, cmd: str, params: dict = None, timeout: int = 10):
    """Send command to a device via HTTP and return parsed JSON."""
    url = f"http://{ip}/ctrl"
    req_params = {"token": token, "cmd": cmd}
    if params:
        req_params.update(params)
    try:
        session = await get_http_session()
        async with session.get(url, params=req_params, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            return await resp.json()
    except asyncio.TimeoutError:
        return {"code": -1, "note": "Timeout"}
    except aiohttp.ClientError as e:
        return {"code": -1, "note": str(e)}
    except Exception as e:
        return {"code": -1, "note": str(e)}


# ── SMS polling & caching ────────────────────────────────────────
async def _querysms_page(ip: str, token: str, slot_num: str, offset: int, limit: int = 50):
    """拉取一页 SIM 卡短信。

    设备分页语义（实测 X31v162）：
      - p1=offset 必须精确等于已读条数（0→51条，50→0条，51→33条）
      - p2=limit 上限 50，填 60 会报 code:101
    设备 WiFi 不稳时会偶发超时，重试两次再放弃。
    """
    last = {"code": -1}
    for attempt in range(3):
        res = await device_call(ip, token, "querysms",
                                {"p1": str(offset), "p2": str(limit), "p4": slot_num})
        if res.get("code") == 0:
            return res
        last = res
        if attempt < 2:
            await asyncio.sleep(1.0)
    return last


async def poll_sms(device_id: str, ip: str, token: str):
    """Fetch new SMS from device and cache locally."""
    try:
        async with db_connection() as db:
            # Device name is the same for every message — query once
            cur = await db.execute("SELECT name FROM devices WHERE id=?", (device_id,))
            dev_row = await cur.fetchone()
            dev_name = dev_row["name"] if dev_row else device_id

            for slot_num in ("1", "2"):
                # 设备 p2 上限是 50（p2=60 会报 code:101），超过 51 条时
                # 必须分页拉取。offset 必须精确等于已读条数，不能跳号。
                results = []
                offset = 0
                for _page in range(20):  # 最多 20 页 = 1020 条，防死循环
                    page = await _querysms_page(ip, token, slot_num, offset, 50)
                    if page.get("code") != 0:
                        break
                    batch = page.get("results") or []
                    if not batch:
                        break
                    results.extend(batch)
                    # 设备按条数推进 offset；本页不足一页说明到底了
                    if len(batch) < 50:
                        break
                    offset += len(batch)

                if not results:
                    continue

                cur = await db.execute(
                    "SELECT MAX(sms_ts) FROM sms WHERE device_id=? AND sim_slot=?",
                    (device_id, f"sim{slot_num}")
                )
                row = await cur.fetchone()
                last_ts = (row[0] or 0)

                for msg in results:
                    sms_ts = _to_int(msg.get("smsTs", 0))
                    if sms_ts <= last_ts:
                        continue
                    direction = "sent" if msg.get("dir") == 1 else "received"
                    phone = msg.get("phNum", "")
                    content = msg.get("smsBd", "")
                    sms_time = _fmt_ts(sms_ts)
                    cur = await db.execute(
                        """INSERT OR IGNORE INTO sms (device_id, sim_slot, phone, content, direction, raw_json, sms_time, sms_ts)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (device_id, f"sim{slot_num}", phone, content, direction,
                         json.dumps(msg, ensure_ascii=False), sms_time, sms_ts)
                    )
                    # Only notify when the row was actually inserted
                    if cur.rowcount:
                        asyncio.create_task(notify_new_sms(dev_name, f"sim{slot_num}", phone, content, direction))
                await db.commit()
    except Exception:
        logger.exception("poll_sms error for %s", device_id)


# ── Lifespan ────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await ensure_api_key()
    await warn_open_webhook()
    asyncio.create_task(sms_polling_loop())
    logger.info("LvYou Panel started")
    yield
    # Cleanup: close global HTTP session
    global _http_session
    if _http_session and not _http_session.closed:
        await _http_session.close()
        _http_session = None
    logger.info("LvYou Panel stopped")


app = FastAPI(title="Lawnet Device Panel", version="1.0.1", lifespan=lifespan)


# ── API Key Auth Middleware ─────────────────────────────────────
async def _get_api_key():
    """Read stored API key from config."""
    try:
        async with db_connection() as db:
            cur = await db.execute("SELECT value FROM config WHERE key='api_key'")
            row = await cur.fetchone()
        return row["value"] if row else ""
    except Exception:
        logger.exception("failed to read api_key from config")
        return ""


async def ensure_api_key():
    """First deploy: generate a random API key, persist it and log it once."""
    async with db_connection() as db:
        cur = await db.execute("SELECT value FROM config WHERE key='api_key'")
        row = await cur.fetchone()
        if row and row["value"]:
            return
        key = secrets.token_urlsafe(32)
        await db.execute(
            "INSERT OR REPLACE INTO config (key, value) VALUES ('api_key', ?)", (key,)
        )
        await db.commit()
    logger.warning("=" * 64)
    logger.warning("首次部署：已自动生成 API 密钥，请立即保存（只显示一次）：")
    logger.warning("    %s", key)
    logger.warning("打开面板登录时需要输入该密钥。")
    logger.warning("=" * 64)


async def warn_open_webhook():
    """Log a warning when /webhook has no IP whitelist configured."""
    try:
        async with db_connection() as db:
            cur = await db.execute("SELECT value FROM config WHERE key='webhook_ips'")
            row = await cur.fetchone()
    except Exception:
        logger.exception("failed to read webhook_ips from config")
        return
    if not row or not (row["value"] or "").strip():
        logger.warning(
            "config 中未配置 webhook_ips，/webhook 将放行所有来源 IP；"
            "建议设置 webhook_ips（逗号分隔）白名单以收紧访问。"
        )


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    """Protect /api/* endpoints with X-API-Key header."""
    path = request.url.path
    # Skip auth for: static files, HTML pages, auth/health endpoints
    if (
        not path.startswith("/api/")
        or path in ("/api/auth", "/api/health")
        or path.startswith("/static/")
    ):
        return await call_next(request)

    stored_key = await _get_api_key()
    if not stored_key:
        # Should not happen (key is generated at startup) — fail closed.
        return JSONResponse({"detail": "API key not initialized"}, status_code=503)

    provided = request.headers.get("X-API-Key", "")
    # Header only: query params would leak the key into logs/referrers
    if not hmac.compare_digest(provided.encode("utf-8"), stored_key.encode("utf-8")):
        return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    return await call_next(request)


@app.post("/api/auth")
async def api_auth(data: dict):
    """Validate API key. Returns {ok: true} if valid."""
    stored_key = await _get_api_key()
    if not stored_key:
        return {"ok": True, "needsSetup": True}
    provided = str(data.get("api_key", ""))
    if not hmac.compare_digest(provided.encode("utf-8"), stored_key.encode("utf-8")):
        raise HTTPException(401, "Invalid API key")
    return {"ok": True}


@app.get("/api/health")
async def api_health():
    """Liveness probe (unauthenticated)."""
    return {"ok": True}

# Serve static files
_static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")


# ── SMS Polling Loop ───────────────────────────────────────────
async def sms_polling_loop():
    """Periodically poll all devices for new SMS."""
    await asyncio.sleep(30)  # Wait for device init
    while True:
        try:
            async with db_connection() as db:
                cur = await db.execute("SELECT id, ip, token FROM devices")
                devices = [dict(r) for r in (await cur.fetchall())]
            for dev in devices:
                try:
                    await poll_sms(dev["id"], dev["ip"], dev["token"])
                except Exception:
                    logger.exception("sms polling failed for device %s", dev.get("id"))
        except Exception:
            logger.exception("sms polling loop iteration failed")
        await asyncio.sleep(60)  # Poll every 60 seconds


# ── DingTalk Notification ───────────────────────────────────────
async def send_dingtalk(msg: str):
    """Send notification to configured DingTalk webhook with signature."""
    webhook_url = None
    secret = None
    try:
        async with db_connection() as db:
            cur = await db.execute("SELECT value FROM config WHERE key='dingtalk_webhook'")
            row = await cur.fetchone()
            cur2 = await db.execute("SELECT value FROM config WHERE key='dingtalk_secret'")
            row2 = await cur2.fetchone()
        if not row or not row["value"]:
            return False
        webhook_url = row["value"]
        secret = row2["value"] if row2 else ""
    except Exception:
        logger.exception("failed to read dingtalk config")
        return False
    try:
        signed_url = _sign_dingtalk_webhook(webhook_url, secret)
        session = await get_http_session()
        payload = {"msgtype": "text", "text": {"content": msg}}
        async with session.post(signed_url, json=payload, timeout=aiohttp.ClientTimeout(total=5)) as resp:
            return resp.status == 200
    except Exception:
        logger.warning("dingtalk push failed", exc_info=True)
        return False


async def notify_new_sms(dev_name: str, slot: str, phone: str, content: str, direction: str):
    """Push SMS notification via DingTalk."""
    emoji = "📩" if direction == "received" else "📤"
    dir_label = "收到" if direction == "received" else "发出"
    msg = f"{emoji} {dev_name} {dir_label}短信\n卡槽：{slot}\n号码：{phone}\n内容：{content}"
    await send_dingtalk(msg)


# ── HTML Pages ──────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def index():
    return _page("dashboard", "控制面板")


@app.get("/sms", response_class=HTMLResponse)
async def sms_page():
    return _page("sms", "短信记录")


@app.get("/devices", response_class=HTMLResponse)
async def devices_page():
    return _page("devices", "设备管理")


@app.get("/logs", response_class=HTMLResponse)
async def logs_page():
    return _page("logs", "通话记录")





# ── API: Devices ────────────────────────────────────────────────
def _public_device(row) -> dict:
    """Device row with the control token masked (never expose it to the browser)."""
    d = dict(row)
    if d.get("token"):
        d["token"] = "***"
    return d


@app.get("/api/devices")
async def api_devices():
    async with db_connection() as db:
        cur = await db.execute("SELECT * FROM devices ORDER BY created_at DESC")
        rows = await cur.fetchall()
    return [_public_device(r) for r in rows]


@app.post("/api/devices")
async def api_add_device(data: dict):
    name = data.get("name", "").strip()
    ip = data.get("ip", "").strip()
    password = data.get("password", "").strip()
    notes = data.get("notes", "").strip()

    if not ip:
        raise HTTPException(400, "IP 不能为空")
    if not password and not data.get("token"):
        raise HTTPException(400, "密码或 token 不能为空")

    token = data.get("token") or calc_token(password)

    # Test connection
    res = await device_call(ip, token, "ping", timeout=5)
    if res.get("code") != 0:
        raise HTTPException(400, f"设备 {ip} 连接失败: {res.get('note','')}")

    dev_id = res.get("devId", ip.replace(".", "-"))

    if not name:
        name = f"Device-{ip.split('.')[-1]}"

    async with db_connection() as db:
        await db.execute(
            "INSERT OR REPLACE INTO devices (id, name, ip, token, notes) VALUES (?,?,?,?,?)",
            (dev_id, name, ip, token, notes)
        )
        await db.commit()
    return {"ok": True, "dev_id": dev_id}


@app.delete("/api/devices/{device_id}")
async def api_delete_device(device_id: str):
    async with db_connection() as db:
        await db.execute("DELETE FROM devices WHERE id=?", (device_id,))
        await db.execute("DELETE FROM sms WHERE device_id=?", (device_id,))
        await db.execute("DELETE FROM call_logs WHERE device_id=?", (device_id,))
        await db.commit()
    return {"ok": True}


@app.put("/api/devices/{device_id}")
async def api_update_device(device_id: str, data: dict):
    allowed = ("name", "ip", "token", "notes")
    sets = []
    vals = []
    for k in allowed:
        if k in data:
            sets.append(f"{k}=?")
            vals.append(data[k])
    if sets:
        vals.append(device_id)
        async with db_connection() as db:
            await db.execute(f"UPDATE devices SET {', '.join(sets)} WHERE id=?", vals)
            await db.commit()
    return {"ok": True}


# ── API: Webhook ────────────────────────────────────────────────
# TODO: Add HMAC signature verification when device firmware supports it.
# For now, webhook is auth-free (devices push directly).
# Set 'webhook_ips' in config (comma separated) to whitelist specific device IPs.

# 绿微 X31 固件 FORWARD_METHOD=90（WEB接口URL）推送的真实格式：
#   p={"type":"sms","bd":"短信内容","ph":"+8613800138000","tm":"1796633457",
#      "slt":"1","dId":"a1b2c3d4e5f6","msIsdn":"13800138000","scName":"淮安移动","cc":""}
# 字段含义：bd=正文 ph=对端号码 tm=秒级时间戳 slt=卡槽 dId=设备ID
#          msIsdn=本机SIM号码 scName=运营商 cc=国家码
# 与固件旧版 type=501/502 格式（phNum/smsBd/smsTs/devId）完全不同，需归一化。

# case 90 报文字段 -> 面板内部字段
_LYWEB_SMS_MAP = {
    "bd": "smsBd",      # 短信正文
    "ph": "phNum",      # 对端号码
    "tm": "smsTs",      # 秒级时间戳（不是毫秒）
    "slt": "slot",      # 卡槽 1/2
    "dId": "devId",     # 设备 ID
    "scName": "simName",
    "msIsdn": "msIsdn",
}


def _normalize_lyweb_payload(data: dict) -> dict:
    """把绿微 case 90 报文归一化成面板内部结构。

    兼容三种输入：
      1. 绿微 case 90：p=<urlencoded JSON>，type 为字符串 "sms"
      2. 旧固件 501/502：type 为整数，字段已是 phNum/smsBd/smsTs
      3. 直接平铺 JSON
    返回统一结构：type(501/502) + devId + slot + phNum + smsBd + smsTs
    """
    # 第一层：解开 p= 包装
    raw = data.get("p")
    if raw and isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            pass
    if not isinstance(data, dict):
        return {}

    out = dict(data)
    # 第二层：把 case 90 字段名搬成内部名
    for src, dst in _LYWEB_SMS_MAP.items():
        if src in data and dst not in out:
            out[dst] = data[src]

    # 第三层：type 归一化
    t = out.get("type")
    if isinstance(t, str):
        # 绿微固件的事件类型编码（见设备页 allowType）：
        #   501 新短信到达   502 短信外发成功   503 短信外发送达报告
        #   601 来电振铃     602 来电接通       603 来电挂断
        #   620 去电拨号     621 去电振铃       622 去电接通   623 去电挂断
        t_low = t.strip().lower()
        if t_low == "sms":
            out["type"] = 501
        elif t_low == "smsreport":
            out["type"] = 503
        elif t_low in ("call", "voice", "calllog"):
            # 笼统的通话事件无法区分振铃/接通/挂断，保守地当作「接通」
            out["type"] = 602
        else:
            out["type"] = _to_int(t, 0)
    return out


# 通话类事件：type -> (direction, action)
_CALL_EVENTS = {
    601: ("incoming", "ringing"),
    602: ("incoming", "answered"),
    603: ("incoming", "ended"),
    620: ("outgoing", "dialing"),
    621: ("outgoing", "ringing"),
    622: ("outgoing", "answered"),
    623: ("outgoing", "ended"),
}


async def _handle_record_upload(request: Request):
    """接收设备推送的通话录音（multipart/form-data，字段名 media）。

    设备把 AMR 音频放在 name="media" 的 part 里，filename 形如
    "<telStartTs>.amr"。telStartTs 是该通电话振铃开始时刻，作为关联键。
    录音先加密再落盘，数据库只存相对路径。
    """
    try:
        form = await request.form()
    except Exception:
        logger.warning("record upload: cannot parse multipart", exc_info=True)
        return JSONResponse({"detail": "Bad multipart"}, status_code=400)

    upload = form.get("media")
    if upload is None or not hasattr(upload, "read"):
        logger.warning("record upload: missing 'media' field, keys=%s", list(form.keys()))
        # 不是录音上传（可能是别的 multipart 请求），按成功返回避免设备重试
        return {"status": "ok"}

    audio = await upload.read()
    filename = getattr(upload, "filename", "") or ""

    # 从文件名推 telStartTs：1796684313.amr
    tel_start = 0
    m = re.match(r"(\d+)", filename)
    if m:
        tel_start = int(m.group(1))

    if not audio:
        logger.warning("record upload: empty audio, filename=%r", filename)
        return JSONResponse({"detail": "Empty audio"}, status_code=400)

    duration = recording.amr_duration_seconds(audio)

    # 录音报文里没有 devId。优先用来源 IP 反查设备；若查不到再退回
    # 「按 telStartTs 反查通话记录」——设备上传录音前必然先发过 601/602/603，
    # 那条记录里带着 devId，比 IP 更可靠（设备换 IP 也不会错）。
    client_ip = request.client.host if request.client else ""
    dev_id = ""
    try:
        async with db_connection() as db:
            cur = await db.execute("SELECT id FROM devices WHERE ip=?", (client_ip,))
            row = await cur.fetchone()
            if row:
                dev_id = row["id"]
            if not dev_id and tel_start:
                # 用 telStartTs 对应的时间戳反查最近的通话记录
                ts_str = _fmt_ts(tel_start)
                cur = await db.execute(
                    "SELECT device_id FROM call_logs WHERE call_time=? "
                    "ORDER BY id DESC LIMIT 1", (ts_str,))
                row = await cur.fetchone()
                if row:
                    dev_id = row["device_id"]
    except Exception:
        logger.exception("record upload: 查询来源设备失败 (ip=%s)", client_ip)
    if not dev_id:
        logger.warning("record upload: 无法确定来源设备 ip=%s telStart=%s，拒绝",
                       client_ip, tel_start)
        return JSONResponse({"detail": "Unknown device"}, status_code=400)

    try:
        rel = recording.save_recording(dev_id, tel_start, audio)
    except recording.RecordCryptoError as exc:
        logger.error("record upload: 加密或保存失败: %s", exc)
        return JSONResponse({"detail": "Storage error"}, status_code=500)

    logger.info("record upload: saved %s (%d bytes, %.1fs) dev=%s telStart=%s",
                rel, len(audio), duration, dev_id, tel_start)

    # 关联到对应通话记录：优先 (设备, telStartTs)，其次时间相近且没有录音的那条
    try:
        async with db_connection() as db:
            call_time = _fmt_ts(tel_start) if tel_start else None
            cur = await db.execute(
                """SELECT id FROM call_logs
                   WHERE device_id=? AND call_time=? AND (record_path IS NULL OR record_path='')
                   ORDER BY id DESC LIMIT 1""",
                (dev_id, call_time),
            ) if call_time else None
            row = await cur.fetchone() if cur else None
            if row:
                await db.execute(
                    """UPDATE call_logs
                       SET record_path=?, rec_duration=?, rec_received=1
                       WHERE id=?""",
                    (rel, duration, row["id"]),
                )
                await db.commit()
                logger.info("record upload: 已关联到通话记录 id=%s", row["id"])
            else:
                logger.warning("record upload: 找不到对应通话记录 telStart=%s，"
                               "文件已保存为 %s", tel_start, rel)
    except Exception:
        logger.exception("record upload: 关联通话记录失败")

    return {"status": "ok"}


@app.post("/webhook")
async def api_webhook(request: Request):
    """Receive push messages from devices (SMS, call, etc.)"""
    # Optional IP whitelist
    try:
        async with db_connection() as db:
            cur = await db.execute("SELECT value FROM config WHERE key='webhook_ips'")
            row = await cur.fetchone()
    except Exception:
        logger.exception("failed to read webhook_ips from config")
        return JSONResponse({"detail": "Internal error"}, status_code=500)
    allowed = [ip.strip() for ip in (row["value"] if row else "").split(",") if ip.strip()]
    if allowed:
        client_ip = request.client.host if request.client else ""
        if client_ip not in allowed:
            logger.warning("webhook rejected: %s not in webhook_ips whitelist", client_ip)
            return JSONResponse({"detail": "Forbidden"}, status_code=403)

    try:
        ct = request.headers.get("content-type", "")
        if "multipart/form-data" in ct:
            # 设备上传通话录音时是这个类型：只有一个 part，name="media"，
            # filename="<telStartTs>.amr"，内容是 AMR-NB 音频。
            # 录音走独立的 TEL_REC_URL，与事件 webhook 是两个入口，
            # 但可能指向同一个路径，所以这里一并处理。
            return await _handle_record_upload(request)
        elif "application/json" in ct:
            data = await request.json()
        else:
            body = await request.body()
            # 绿微固件发的是 application/x-www-form-urlencoded，但内容是
            # p={%22type%22:...} 这种「JSON 内嵌在表单字段里」的形式。
            # 注意：不能先 unquote 再 parse_qsl —— 那会把 %2B（+）当成空格，
            # 导致国际号码 +8613900139000 变成 " 8613900139000"。
            # 只交给 parse_qsl 解码一次即可。
            data = dict(parse_qsl(body.decode("utf-8")))
    except Exception:
        logger.warning("webhook: malformed request body", exc_info=True)
        return JSONResponse({"detail": "Bad request"}, status_code=400)

    if not isinstance(data, dict):
        return JSONResponse({"detail": "Bad request"}, status_code=400)

    # 归一化：兼容绿微 case 90 与旧固件 501/502 两种格式
    data = _normalize_lyweb_payload(data)

    try:
        msg_type = int(data.get("type", 0))
    except (TypeError, ValueError):
        return JSONResponse({"detail": "Invalid 'type' field"}, status_code=400)
    dev_id = data.get("devId", "")

    if msg_type == 501:  # New SMS received
        slot = f"sim{data.get('slot', 1)}"
        phone = data.get("phNum", "")
        content = data.get("smsBd", "")
        # 旧固件 smsTs 是毫秒（13 位），绿微 case 90 的 tm 是秒（10 位）。
        # 按数量级自适应，避免 10 位值被 //1000 变成 1970 年。
        sms_ts = _to_int(data.get("smsTs", 0))
        if sms_ts > 10_000_000_000:  # > 1e10 认为是毫秒
            sms_ts //= 1000
        if not sms_ts:
            sms_ts = _to_int(data.get("msgTs", 0))
        sms_time = _fmt_ts(sms_ts)

        async with db_connection() as db:
            try:
                cur = await db.execute(
                    """INSERT OR IGNORE INTO sms (device_id, sim_slot, phone, content, direction, raw_json, sms_time, sms_ts)
                       VALUES (?, ?, ?, ?, 'received', ?, ?, ?)""",
                    (dev_id, slot, phone, content, json.dumps(data, ensure_ascii=False), sms_time, sms_ts)
                )
                inserted = cur.rowcount
                await db.commit()
            except sqlite3.IntegrityError:
                # OR IGNORE doesn't cover FK violations: device not registered
                logger.warning("webhook: sms push from unknown device %r rejected", dev_id)
                return JSONResponse({"detail": "Unknown device"}, status_code=400)
            # Get device name for notification
            cur = await db.execute("SELECT name FROM devices WHERE id=?", (dev_id,))
            dev_row = await cur.fetchone()
            dev_name = dev_row["name"] if dev_row else dev_id
        if inserted:  # dedupe: only notify for newly inserted rows
            asyncio.create_task(notify_new_sms(dev_name, slot, phone, content, "received"))

    elif msg_type == 502:  # Sent SMS success
        slot = f"sim{data.get('slot', 1)}"
        phone = data.get("phNum", "")
        content = data.get("smsBd", "")
        # 同样自适应秒/毫秒
        sms_ts = _to_int(data.get("devSmsTs", data.get("msgTs", data.get("smsTs", 0))))
        if sms_ts > 10_000_000_000:
            sms_ts //= 1000
        sms_time = _fmt_ts(sms_ts)

        async with db_connection() as db:
            try:
                cur = await db.execute(
                    """INSERT OR IGNORE INTO sms (device_id, sim_slot, phone, content, direction, raw_json, sms_time, sms_ts)
                       VALUES (?, ?, ?, ?, 'sent', ?, ?, ?)""",
                    (dev_id, slot, phone, content, json.dumps(data, ensure_ascii=False), sms_time, sms_ts)
                )
                inserted = cur.rowcount
                await db.commit()
            except sqlite3.IntegrityError:
                logger.warning("webhook: sms push from unknown device %r rejected", dev_id)
                return JSONResponse({"detail": "Unknown device"}, status_code=400)
            cur = await db.execute("SELECT name FROM devices WHERE id=?", (dev_id,))
            dev_row = await cur.fetchone()
            dev_name = dev_row["name"] if dev_row else dev_id
        if inserted:  # dedupe: only notify for newly inserted rows
            asyncio.create_task(notify_new_sms(dev_name, slot, phone, content, "sent"))

    elif msg_type in _CALL_EVENTS:  # 通话事件 601/602/603/620/621/622/623
        #
        # 固件真实字段（实测 X31v162）：
        #   telDir          1=来电 0=去电
        #   telStartTs      振铃开始时刻（同一通电话的三个事件共用，作为关联键）
        #   telConnectedTs  接通时刻（未接通为 0）
        #   telEndTs        挂断时刻（未挂断为 0）
        #   phNum / slot / devId
        #
        # 一通电话会产生多行事件（601 振铃 → 602 接通 → 603 挂断），
        # 它们共享同一个 telStartTs，用这个键合并成一行，逐步更新状态和时长。
        direction = "outgoing" if _to_int(data.get("telDir", 1)) == 0 else "incoming"
        slot = f"sim{data.get('slot', 1)}"
        phone = data.get("phNum", "")

        tel_start = _to_int(data.get("telStartTs", 0))
        tel_conn = _to_int(data.get("telConnectedTs", 0))
        tel_end = _to_int(data.get("telEndTs", 0))
        if tel_start > 10_000_000_000:
            tel_start //= 1000
        if tel_conn > 10_000_000_000:
            tel_conn //= 1000
        if tel_end > 10_000_000_000:
            tel_end //= 1000
        # 兜底：老固件若无 telStartTs，退回 msgTs
        if not tel_start:
            tel_start = _to_int(data.get("msgTs", 0))
            if tel_start > 10_000_000_000:
                tel_start //= 1000

        # 时长 = 挂断 - 接通；只有真正接通过才有值
        duration = (tel_end - tel_conn) if (tel_conn and tel_end and tel_end >= tel_conn) else 0

        # 该事件自身的状态
        action = _CALL_EVENTS[msg_type][1]
        call_time = _fmt_ts(tel_start or _to_int(data.get("msgTs", 0)))

        async with db_connection() as db:
            try:
                # 先用 telStartTs 找同一通电话的已有记录（按时间容差兜底匹配）
                cur = await db.execute(
                    """SELECT id, action FROM call_logs
                       WHERE device_id=? AND sim_slot=? AND phone=? AND call_time=?
                       ORDER BY id DESC LIMIT 1""",
                    (dev_id, slot, phone, call_time)
                )
                existing = await cur.fetchone()
                if existing:
                    await db.execute(
                        """UPDATE call_logs
                           SET action=?, duration=?, raw_json=?
                           WHERE id=?""",
                        (action, duration, json.dumps(data, ensure_ascii=False), existing["id"])
                    )
                else:
                    await db.execute(
                        """INSERT INTO call_logs
                           (device_id, sim_slot, phone, direction, action, duration, raw_json, call_time)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (dev_id, slot, phone, direction, action, duration,
                         json.dumps(data, ensure_ascii=False), call_time)
                    )
                await db.commit()
            except sqlite3.IntegrityError:
                logger.warning("webhook: call push from unknown device %r rejected", dev_id)
                return JSONResponse({"detail": "Unknown device"}, status_code=400)
        logger.info("webhook: call %s %s %s dur=%ss telStart=%s",
                    direction, phone, action, duration, tel_start)

    elif msg_type in (695, 696):  # 录音上报成功 / 失败
        # 录音文件本身由设备上传到 TEL_REC_URL（另一条 POST），
        # 这里收到的是结果通知。695=成功 696=失败。
        tel_start = _to_int(data.get("telStartTs", 0))
        if tel_start > 10_000_000_000:
            tel_start //= 1000
        if msg_type == 696:
            logger.warning("webhook: 录音上报失败 dev=%s telStart=%s phNum=%s",
                           dev_id, tel_start, data.get("phNum"))
        else:
            logger.info("webhook: 录音上报成功 dev=%s telStart=%s phNum=%s",
                        dev_id, tel_start, data.get("phNum"))

    return {"status": "ok"}


# ── API: Device Status ──────────────────────────────────────────
@app.get("/api/devices/{device_id}/status")
async def api_device_status(device_id: str):
    async with db_connection() as db:
        cur = await db.execute("SELECT * FROM devices WHERE id=?", (device_id,))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "设备不存在")

    dev = dict(row)
    res = await device_call(dev["ip"], dev["token"], "stat", timeout=10)
    return {"device": _public_device(dev), "status": res}


@app.get("/api/devices/status/all")
async def api_all_status():
    async with db_connection() as db:
        cur = await db.execute("SELECT * FROM devices ORDER BY name")
        rows = await cur.fetchall()
        devices = [dict(r) for r in rows]

    async def fetch_status(dev):
        try:
            res = await device_call(dev["ip"], dev["token"], "stat", timeout=3)
        except Exception:
            res = {"code": -1, "note": "offline"}
        return {"device": _public_device(dev), "status": res}

    results = await asyncio.gather(*[fetch_status(d) for d in devices])
    return results


# ── API: Commands ───────────────────────────────────────────────
@app.post("/api/devices/{device_id}/cmd/{cmd}")
async def api_device_cmd(device_id: str, cmd: str, data: dict = None):
    async with db_connection() as db:
        cur = await db.execute("SELECT * FROM devices WHERE id=?", (device_id,))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "设备不存在")

    dev = dict(row)
    params = data or {}

    # If sending SMS, also cache it
    if cmd == "sendsms":
        slot_num = str(params.get("p1", "1"))
        phone = params.get("p2", "")
        content = params.get("p3", "")
        res = await device_call(dev["ip"], dev["token"], "sendsms", {"p1": slot_num, "p2": phone, "p3": content})
        if res.get("code") == 0:
            async with db_connection() as db:
                await db.execute(
                    "INSERT INTO sms (device_id, sim_slot, phone, content, direction, sms_time, sms_ts) VALUES (?,?,?,?,?,datetime('now','localtime'),strftime('%s','now'))",
                    (device_id, f"sim{slot_num}", phone, content, "sent")
                )
                await db.commit()
                cur = await db.execute("SELECT name FROM devices WHERE id=?", (device_id,))
                dev_row = await cur.fetchone()
                dev_name = dev_row["name"] if dev_row else device_id
            asyncio.create_task(notify_new_sms(dev_name, f"sim{slot_num}", phone, content, "sent"))
        return res

    # Generic command
    res = await device_call(dev["ip"], dev["token"], cmd, params)
    return res


# ── API: SMS ────────────────────────────────────────────────────
@app.get("/api/sms")
async def api_sms(
    device_id: str = Query(None),
    phone: str = Query(None),
    keyword: str = Query(None),
    direction: str = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(30, ge=1, le=200),
):
    where = ["1=1"]
    qparams = []

    if device_id:
        where.append("device_id=?")
        qparams.append(device_id)
    if phone:
        where.append("phone LIKE ?")
        qparams.append(f"%{phone}%")
    if keyword:
        where.append("content LIKE ?")
        qparams.append(f"%{keyword}%")
    if direction:
        where.append("direction=?")
        qparams.append(direction)

    where_sql = " AND ".join(where)
    offset = (page - 1) * per_page

    async with db_connection() as db:
        cur = await db.execute(f"SELECT COUNT(*) FROM sms WHERE {where_sql}", qparams)
        total = (await cur.fetchone())[0]

        cur = await db.execute(
            f"""SELECT s.*, d.name as device_name, d.ip as device_ip
               FROM sms s LEFT JOIN devices d ON s.device_id=d.id
               WHERE {where_sql}
               ORDER BY s.sms_time DESC
               LIMIT ? OFFSET ?""",
            qparams + [per_page, offset]
        )
        rows = await cur.fetchall()

    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "items": [dict(r) for r in rows],
    }


@app.post("/api/sms/refresh/{device_id}")
async def api_refresh_sms(device_id: str):
    """Manually refresh SMS cache from device."""
    async with db_connection() as db:
        cur = await db.execute("SELECT * FROM devices WHERE id=?", (device_id,))
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "设备不存在")

    dev = dict(row)
    await poll_sms(device_id, dev["ip"], dev["token"])
    return {"ok": True}


# ── API: Settings ──────────────────────────────────────────────
_SECRET_CONFIG_KEYS = {"api_key", "dingtalk_secret"}


@app.get("/api/settings")
async def api_get_settings():
    async with db_connection() as db:
        cur = await db.execute("SELECT key, value FROM config")
        rows = await cur.fetchall()
    cfg = {r["key"]: r["value"] for r in rows}
    out = dict(cfg)
    out["has_api_key"] = bool(cfg.get("api_key"))
    # Never return secrets in plaintext
    for k in _SECRET_CONFIG_KEYS:
        out[k] = "***" if cfg.get(k) else ""
    return out


@app.post("/api/settings")
async def api_save_settings(data: dict):
    async with db_connection() as db:
        for key, value in data.items():
            # Masked or empty secret values mean "keep the stored one"
            if key in _SECRET_CONFIG_KEYS and str(value) in ("***", ""):
                continue
            await db.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)", (key, str(value)))
        await db.commit()
    return {"ok": True}


@app.post("/api/test-dingtalk")
async def api_test_dingtalk():
    """Test DingTalk webhook via backend proxy (avoids CORS)."""
    webhook_url = None
    secret = None
    async with db_connection() as db:
        cur = await db.execute("SELECT value FROM config WHERE key='dingtalk_webhook'")
        row = await cur.fetchone()
        cur2 = await db.execute("SELECT value FROM config WHERE key='dingtalk_secret'")
        row2 = await cur2.fetchone()
    if not row or not row["value"]:
        raise HTTPException(400, "未配置钉钉 Webhook")
    webhook_url = row["value"]
    secret = row2["value"] if row2 else ""
    try:
        signed_url = _sign_dingtalk_webhook(webhook_url, secret)
        session = await get_http_session()
        payload = {"msgtype": "text", "text": {"content": "✅ LvYou Panel 钉钉推送测试成功！"}}
        async with session.post(signed_url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            result = await resp.text()
            return {"ok": resp.status == 200, "status": resp.status, "body": result}
    except Exception as e:
        return {"ok": False, "status": 0, "body": str(e)}


# ── API: Summary Stats ──────────────────────────────────────────
@app.get("/api/stats")
async def api_stats():
    async with db_connection() as db:
        cur = await db.execute("""
            SELECT
                (SELECT COUNT(*) FROM devices),
                (SELECT COUNT(*) FROM sms),
                (SELECT COUNT(*) FROM sms WHERE direction='received'),
                (SELECT COUNT(*) FROM sms WHERE direction='sent'),
                (SELECT COUNT(*) FROM call_logs)
        """)
        row = await cur.fetchone()
    return {
        "devices": row[0],
        "sms_total": row[1],
        "sms_received": row[2],
        "sms_sent": row[3],
        "call_total": row[4],
    }


# ── API: Call Logs ──────────────────────────────────────────────
@app.get("/api/calls/{call_id}/recording")
async def api_call_recording(call_id: int):
    """下载/播放通话录音。

    文件在磁盘上是加密的，这里解密后以 audio/amr 返回。
    浏览器多数不支持直接播放 AMR，前端用 <audio> 或提示下载。
    """
    async with db_connection() as db:
        cur = await db.execute(
            "SELECT record_path, phone, call_time FROM call_logs WHERE id=?", (call_id,)
        )
        row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "通话记录不存在")
    if not row["record_path"]:
        raise HTTPException(404, "该通话没有录音")

    try:
        audio = recording.load_recording(row["record_path"])
    except recording.RecordCryptoError as exc:
        logger.error("recording decrypt failed for call %s: %s", call_id, exc)
        raise HTTPException(500, f"录音读取失败: {exc}")

    fname = f"{row['call_time'].replace(':','').replace(' ','_')}_{row['phone']}.amr".replace("/", "_")
    from fastapi.responses import Response
    return Response(
        content=audio,
        media_type="audio/amr",
        headers={"Content-Disposition": f'inline; filename="{fname}"'},
    )


@app.get("/api/logs")
async def api_logs(
    device_id: str = Query(None),
    phone: str = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(30, ge=1, le=200),
):
    where = ["1=1"]
    qparams = []
    if device_id:
        where.append("device_id=?")
        qparams.append(device_id)
    if phone:
        where.append("phone LIKE ?")
        qparams.append(f"%{phone}%")

    where_sql = " AND ".join(where)
    offset = (page - 1) * per_page

    async with db_connection() as db:
        cur = await db.execute(f"SELECT COUNT(*) FROM call_logs WHERE {where_sql}", qparams)
        total = (await cur.fetchone())[0]
        cur = await db.execute(
            f"""SELECT c.*, d.name as device_name
               FROM call_logs c LEFT JOIN devices d ON c.device_id=d.id
               WHERE {where_sql} ORDER BY c.call_time DESC LIMIT ? OFFSET ?""",
            qparams + [per_page, offset]
        )
        rows = await cur.fetchall()
    return {"total": total, "page": page, "per_page": per_page, "items": [dict(r) for r in rows]}


# ══════════════════════════════════════════════════════════════════
#  FRONTEND (template referencing external static files)
# ══════════════════════════════════════════════════════════════════

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__ - 设备群控</title>
<link rel="stylesheet" href="/static/style.css">
</head>
<body>

<nav>
<span class="logo">📡 设备群控</span>
<a href="/" class="__NAV_DASH__">控制面板</a>
<a href="/sms" class="__NAV_SMS__">短信记录</a>
<a href="/logs" class="__NAV_LOG__">通话记录</a>
<a href="/devices" class="__NAV_DEV__">设备管理</a>
<button type="button" class="api-badge" id="apiBadge" onclick="goSettings()" title="API 认证状态，点击前往设置">🔒 <span id="apiBadgeText">认证检查中…</span></button>
</nav>

<main>
<div id="page-dashboard" class="__PAGE_DASH__">
  <div class="refresh-bar"><span>最后刷新：</span><span id="lastRefresh">-</span>
    <button class="btn btn-sm" onclick="refreshAll(this)" id="refreshBtn">🔄 刷新</button>
  </div>
  <div class="stats-grid" id="statsCards"></div>
  <div class="card" style="margin-bottom:16px;overflow:hidden">
    <div style="display:flex;justify-content:space-between;align-items:center;cursor:pointer" onclick="document.getElementById('settingsBody').classList.toggle('mr');var s=document.getElementById('settingsBody').classList.contains('mr')?'▶ 展开设置':'▼ 收起设置';document.getElementById('settingsHint').textContent=s">
      <h2 style="margin:0">⚙️ 设置 <span id="dingtalkStatus" style="font-size:11px;font-weight:400"></span></h2>
      <span style="font-size:11px;color:var(--sub)" id="settingsHint">▶ 展开设置</span>
    </div>
    <div id="settingsBody" class="mr" style="margin-top:10px">
      <div style="margin-bottom:10px;padding-bottom:10px;border-bottom:1px solid var(--border)">
        <div style="font-size:13px;font-weight:600;margin-bottom:5px">🔔 钉钉推送</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          <input id="dingtalkWebhook" placeholder="Webhook 地址" style="flex:2;min-width:160px;padding:8px;border:1px solid var(--border);border-radius:8px;font-size:12px">
          <input id="dingtalkSecret" placeholder="加签密钥(可选)" style="flex:1;min-width:120px;padding:8px;border:1px solid var(--border);border-radius:8px;font-size:12px">
          <button class="btn btn-p btn-sm" onclick="saveDingtalk(this)">保存</button>
          <button class="btn btn-sm" onclick="testDingtalk(this)">测试</button>
        </div>
      </div>
      <div style="margin-bottom:10px;padding-bottom:10px;border-bottom:1px solid var(--border)">
        <div style="font-size:13px;font-weight:600;margin-bottom:5px">🔑 API 密钥</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          <input id="apiKeyInput" type="password" placeholder="输入新密钥以更换（留空保持不变）" style="flex:2;min-width:160px;padding:8px;border:1px solid var(--border);border-radius:8px;font-size:12px">
          <button class="btn btn-p btn-sm" onclick="saveApiKey(this)">保存</button>
          <span id="apiKeyStatus" style="font-size:11px;color:var(--sub)"></span>
        </div>
      </div>
      <div>
        <div style="font-size:13px;font-weight:600;margin-bottom:5px">➕ 添加设备</div>
        <form onsubmit="quickAddDevice(event)">
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <input id="qaName" placeholder="名称" style="flex:1;min-width:80px;padding:8px;border:1px solid var(--border);border-radius:8px;font-size:12px">
            <input id="qaIP" placeholder="IP *" required style="flex:1;min-width:100px;padding:8px;border:1px solid var(--border);border-radius:8px;font-size:12px">
            <input id="qaPwd" type="password" placeholder="密码 *" required style="flex:1;min-width:80px;padding:8px;border:1px solid var(--border);border-radius:8px;font-size:12px">
            <button class="btn btn-p btn-sm" type="submit">添加</button>
          </div>
        </form>
      </div>
    </div>
  </div>
  <div class="device-grid" id="deviceGrid"></div>
</div>

<div id="page-sms" class="__PAGE_SMS__">
  <h2 style="margin-bottom:16px">📩 短信记录</h2>
  <div class="search-bar">
    <select id="smsDevFilter" onchange="loadSMS()"><option value="">全部设备</option></select>
    <input id="smsPhoneFilter" placeholder="手机号" oninput="loadSMS()">
    <input id="smsKwFilter" placeholder="内容关键词" oninput="loadSMS()">
    <select id="smsDirFilter" onchange="loadSMS()"><option value="">全部方向</option><option value="received">接收</option><option value="sent">发送</option></select>
    <button class="btn btn-p" onclick="loadSMS()">搜索</button>
  </div>
  <div class="sms-table-container"><table class="tbl sms-table"><thead><tr>
    <th>时间</th><th>设备</th><th>卡槽</th><th>方向</th><th>号码</th><th>内容</th>
  </tr></thead><tbody id="smsTableBody"></tbody></table></div>
  <div class="pg" id="smsPagination"></div>
</div>

<div id="page-logs" class="__PAGE_LOG__">
  <h2 style="margin-bottom:16px">📞 通话记录</h2>
  <div class="search-bar">
    <select id="logDevFilter" onchange="loadLogs()"><option value="">全部设备</option></select>
    <input id="logPhoneFilter" placeholder="手机号" oninput="loadLogs()">
    <button class="btn btn-p" onclick="loadLogs()">搜索</button>
  </div>
  <div style="overflow-x:auto"><table class="tbl"><thead><tr>
    <th>时间</th><th>设备</th><th>方向</th><th>号码</th><th>操作</th><th>时长</th><th>录音</th>
  </tr></thead><tbody id="logTableBody"></tbody></table></div>
  <div class="pg" id="logPagination"></div>
</div>

<div id="page-devices" class="__PAGE_DEV__">
  <h2 style="margin-bottom:16px">⚙️ 设备管理</h2>
  <div class="card">
    <h2>添加设备</h2>
    <form id="addForm" onsubmit="addDevice(event)">
      <div class="form-row">
        <div class="form-group"><label>名称</label><input id="addName" placeholder="可选"></div>
        <div class="form-group"><label>IP 地址 *</label><input id="addIP" placeholder="192.168.x.x" required></div>
        <div class="form-group"><label>管理员密码 *</label><input id="addPwd" type="password" placeholder="管理员密码" required></div>
      </div>
      <button class="btn btn-p" type="submit">+ 添加设备</button>
    </form>
  </div>
  <div style="overflow-x:auto"><table class="tbl"><thead><tr>
    <th>ID</th><th>名称</th><th>IP</th><th>备注</th><th>添加时间</th><th>操作</th>
  </tr></thead><tbody id="devTableBody"></tbody></table></div>
</div>
</main>

<div class="toast" id="toast"></div>

<script src="/static/app.js"></script>
</body>
</html>"""


def _page(page_id: str, title: str) -> str:
    active = lambda p: "active" if p == page_id else ""
    show = lambda p: "" if p == page_id else "mr"
    return (HTML_TEMPLATE
        .replace("__TITLE__", title)
        .replace("__NAV_DASH__", active("dashboard"))
        .replace("__NAV_SMS__", active("sms"))
        .replace("__NAV_LOG__", active("logs"))
        .replace("__NAV_DEV__", active("devices"))
        .replace("__PAGE_DASH__", show("dashboard"))
        .replace("__PAGE_SMS__", show("sms"))
        .replace("__PAGE_LOG__", show("logs"))
        .replace("__PAGE_DEV__", show("devices"))
    )


# ── Entry ──────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=34567)

