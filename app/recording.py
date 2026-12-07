"""录音文件加密存储。

设备把通话录音以 multipart/form-data 推过来，字段名 media，
内容是 AMR-NB 音频（魔数 #!AMR\\n）。

存储策略：
- 落盘前用 AES-256-GCM 加密，密钥来自环境变量 REC_KEY
- 每个文件独立随机 nonce，密文格式: MAGIC(4) + nonce(12) + ciphertext
- 不做任何清理，永久保留
- 播放时解密到临时文件，不把明文写到磁盘长期驻留
"""

from __future__ import annotations

import os
import secrets
import tempfile
from pathlib import Path
from typing import Optional

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    _HAS_CRYPTO = True
except ImportError:  # pragma: no cover
    _HAS_CRYPTO = False

MAGIC = b"REC1"
NONCE_LEN = 12
KEY_ENV = "REC_KEY"


class RecordCryptoError(RuntimeError):
    pass


def _get_key() -> bytes:
    """读取 32 字节密钥。支持 hex(64字符) 或 base64 或原始 32 字节。"""
    raw = os.environ.get(KEY_ENV, "").strip()
    if not raw:
        raise RecordCryptoError(
            f"环境变量 {KEY_ENV} 未设置。生成方法："
            "python3 -c \"import secrets;print(secrets.token_hex(32))\""
        )
    # hex 优先
    if len(raw) == 64:
        try:
            return bytes.fromhex(raw)
        except ValueError:
            pass
    b = raw.encode()
    if len(b) == 32:
        return b
    # 其余按任意口令派生固定长度密钥（确定性，便于长期保存）
    import hashlib
    return hashlib.sha256(b).digest()


def encrypt_bytes(plaintext: bytes) -> bytes:
    """加密并返回 MAGIC + nonce + ciphertext。"""
    if not _HAS_CRYPTO:
        raise RecordCryptoError("缺少 cryptography 库，无法加密录音")
    key = _get_key()
    nonce = secrets.token_bytes(NONCE_LEN)
    ct = AESGCM(key).encrypt(nonce, plaintext, None)
    return MAGIC + nonce + ct


def decrypt_bytes(blob: bytes) -> bytes:
    """解密 MAGIC + nonce + ciphertext。"""
    if not _HAS_CRYPTO:
        raise RecordCryptoError("缺少 cryptography 库，无法解密录音")
    if not blob.startswith(MAGIC):
        raise RecordCryptoError("不是本系统加密的录音文件（魔数不匹配）")
    nonce = blob[len(MAGIC):len(MAGIC) + NONCE_LEN]
    ct = blob[len(MAGIC) + NONCE_LEN:]
    key = _get_key()
    try:
        return AESGCM(key).decrypt(nonce, ct, None)
    except Exception as exc:
        raise RecordCryptoError(f"解密失败（密钥错误或文件损坏）: {exc}") from exc


def storage_dir() -> Path:
    base = Path(os.environ.get("DATA_DIR", "/data"))
    d = base / "recordings"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_recording(device_id: str, tel_start: int, audio: bytes) -> str:
    """加密并落盘，返回相对路径（存库用）。"""
    if not audio:
        raise RecordCryptoError("录音内容为空")
    d = storage_dir() / device_id
    d.mkdir(parents=True, exist_ok=True)
    fname = f"{tel_start}.amr.enc"
    target = d / fname
    blob = encrypt_bytes(audio)
    # 原子写：先写临时文件再改名，避免断电留下半截文件
    tmp = target.with_suffix(".tmp")
    with open(tmp, "wb") as f:
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    rel = target.relative_to(Path(os.environ.get("DATA_DIR", "/data")))
    return str(rel)


def load_recording(rel_path: str) -> bytes:
    base = Path(os.environ.get("DATA_DIR", "/data"))
    p = (base / rel_path).resolve()
    # 防目录穿越：必须落在 recordings 目录内
    root = (base / "recordings").resolve()
    if root not in p.parents and p != root:
        raise RecordCryptoError("非法录音路径")
    if not p.exists():
        raise RecordCryptoError("录音文件不存在")
    return decrypt_bytes(p.read_bytes())


def decrypt_to_tempfile(rel_path: str) -> Path:
    """解密到临时文件供下载/播放。调用方负责删除。"""
    audio = load_recording(rel_path)
    fd, name = tempfile.mkstemp(suffix=".amr")
    with os.fdopen(fd, "wb") as f:
        f.write(audio)
    return Path(name)


def amr_duration_seconds(audio: bytes) -> float:
    """从 AMR-NB 帧数推算时长（每帧 20ms）。

    设备发的是 AMR-NB（#!AMR\\n），帧长由帧头 mode 决定。
    """
    if not audio.startswith(b"#!AMR\n"):
        return 0.0
    body = audio[6:]
    # AMR-NB payload 长度表（不含帧头 1 字节）
    ft = {0: 12, 1: 13, 2: 15, 3: 17, 4: 19, 5: 20, 6: 26, 7: 31,
          8: 12, 9: 13, 10: 15, 11: 17, 12: 19, 13: 20, 14: 26, 15: 31}
    i = 0
    frames = 0
    while i < len(body):
        mode = (body[i] >> 3) & 0x0F
        ln = ft.get(mode)
        if not ln:
            break
        i += ln + 1
        frames += 1
    return frames * 20 / 1000.0
