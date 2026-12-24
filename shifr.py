"""Шифрование: AES-256-GCM. S закрывает историю и настройки, D — то, что видит страница. D завёрнут паролем каждого человека."""
import base64, gzip, hashlib, json, os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ITER = 600_000
b64 = lambda b: base64.b64encode(b).decode()
raz = base64.b64decode


def zakryt(key, data):
    iv = os.urandom(12)
    return iv + AESGCM(key).encrypt(iv, gzip.compress(data, 9), None)


def otkryt(key, blob): return gzip.decompress(AESGCM(key).decrypt(blob[:12], blob[12:], None))


def iz_parolya(login, parol, salt): return hashlib.pbkdf2_hmac("sha256", f"{login.strip().lower()}\n{parol.strip()}".encode(), salt, ITER, 32)


def zavernut(d, login, parol):
    """Строка для vhod.json: логина и пароля в ней нет."""
    salt, iv = os.urandom(16), os.urandom(12)
    return dict(s=b64(salt), i=b64(iv), k=b64(AESGCM(iz_parolya(login, parol, salt)).encrypt(iv, d, None)))


def razvernut(vhod, login, parol):
    for u in vhod["u"]:
        try: return AESGCM(iz_parolya(login, parol, raz(u["s"]))).decrypt(raz(u["i"]), raz(u["k"]), None)
        except Exception: pass
