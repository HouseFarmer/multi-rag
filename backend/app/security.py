"""口令哈希：PBKDF2-HMAC-SHA256 加盐 + 常量时间校验。

为什么用 PBKDF2 而不是 bcrypt/argon2：
  - 纯标准库实现，镜像与 CI 零额外依赖，不会因为缺 wheel 装不上；
  - OWASP 口令存储指南认可 PBKDF2-HMAC-SHA256（迭代次数 >= 600k）；
  - 后续要换 argon2，只需改本文件与 ``needs_rehash``。

存储格式（与 Django 类似，把算法与参数一起存下来，便于升级）::

    pbkdf2_sha256$<iterations>$<salt_hex>$<hash_hex>

历史遗留格式：单次无盐 SHA-256 的 64 位十六进制串。``verify_password`` 仍然
支持它，登录成功后由调用方按 ``needs_rehash`` 的结果自动升级。
"""
import hashlib
import hmac
import secrets

ALGORITHM = "pbkdf2_sha256"
ITERATIONS = 600_000
SALT_BYTES = 16

_LEGACY_HEX_LEN = 64
_HEX_CHARS = set("0123456789abcdefABCDEF")


def hash_password(password: str) -> str:
    """生成带随机盐的 PBKDF2 哈希，同一口令每次结果都不同"""
    salt = secrets.token_hex(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS)
    return f"{ALGORITHM}${ITERATIONS}${salt}${digest.hex()}"


def is_legacy_hash(stored: str) -> bool:
    """判断是否为旧的单次无盐 SHA-256 哈希"""
    s = (stored or "").strip()
    if len(s) != _LEGACY_HEX_LEN:
        return False
    return set(s) <= _HEX_CHARS


def verify_password(password: str, stored: str) -> bool:
    """常量时间校验口令，兼容旧格式哈希（用于平滑迁移）"""
    stored = (stored or "").strip()
    if not stored:
        return False

    if is_legacy_hash(stored):
        legacy = hashlib.sha256(password.encode()).hexdigest()
        return hmac.compare_digest(legacy, stored.lower())

    try:
        algorithm, iterations, salt, expected = stored.split("$")
        iterations = int(iterations)
    except ValueError:  # 字段数不对或迭代次数不是数字
        return False

    if algorithm != ALGORITHM:
        return False

    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    return hmac.compare_digest(digest.hex(), expected)


def needs_rehash(stored: str) -> bool:
    """哈希是否为旧格式或参数过低（需要重新计算）"""
    stored = (stored or "").strip()
    if is_legacy_hash(stored):
        return True
    try:
        algorithm, iterations, _, _ = stored.split("$")
        return algorithm != ALGORITHM or int(iterations) < ITERATIONS
    except ValueError:
        return True
