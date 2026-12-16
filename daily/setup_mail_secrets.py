"""一键配置排查报告的邮件发送 Secrets（E235）。

给一个 QQ/163 邮箱 + 授权码，脚本自动把 6 个 SMTP Secret 加密写入
GitHub 仓库，并设 MAIL_TO 为收件邮箱（默认 trista_rowe@outlook.com）。
凭据只在命令行参数里出现，不落盘、不进版本库、不经第三方。

用法：
    python daily/setup_mail_secrets.py \
        --user 你的号@qq.com --pass 16位授权码

可选参数：
    --provider qq|163   指定服务商（默认按邮箱后缀自动判断）
    --to 收件邮箱        默认 trista_rowe@outlook.com
    --from-name 显示名   默认「理财看板排查」

前置：本机需有 GitHub token（.git/git-credentials 或环境变量 GH_TOKEN），
      以及 pynacl（缺则脚本自动安装）。
"""
import argparse
import base64
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

REPO = "tristarowe/wealth-dashboard"
DEFAULT_TO = "trista_rowe@outlook.com"

PROVIDERS = {
    "qq": {"host": "smtp.qq.com", "port": "465"},
    "163": {"host": "smtp.163.com", "port": "465"},
    "126": {"host": "smtp.126.com", "port": "465"},
    "foxmail": {"host": "smtp.qq.com", "port": "465"},
}


def ensure_pynacl():
    try:
        from nacl.public import SealedBox  # noqa: F401
        return True
    except ImportError:
        print("安装 pynacl…", file=sys.stderr)
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "pynacl"])
            return True
        except Exception as exc:
            print("pynacl 安装失败：%s" % repr(exc), file=sys.stderr)
            return False


def load_token():
    tok = os.environ.get("GH_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        return tok
    here = os.path.dirname(os.path.abspath(__file__))
    cred = os.path.join(here, "..", ".git", "git-credentials")
    try:
        text = open(cred, encoding="utf-8").read()
        m = re.search(r"(gh[pous]_[A-Za-z0-9]+)", text)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def api(url, token, method="GET", payload=None, retries=4):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": "Bearer %s" % token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "wealth-mail-setup",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    last = None
    for i in range(retries):
        req = urllib.request.Request(url, data=data, method=method)
        for k, v in headers.items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                # PUT secret 成功时 GitHub 返回 204 No Content（空 body），不能当 JSON 解析
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "ignore")
            raise RuntimeError("HTTP %s %s" % (exc.code, body[:200]))
        except Exception as exc:
            last = exc
            if i < retries - 1:
                continue
    raise last


def put_secret(token, name, value, pub):
    from nacl.public import SealedBox, PublicKey
    from nacl.encoding import Base64Encoder

    # GitHub 返回的 key 是 base64 编码的 Ed25519 公钥；必须先构造 PublicKey 对象
    pk = PublicKey(pub["key"], encoder=Base64Encoder)
    sealed = SealedBox(pk).encrypt(value.encode("utf-8"))
    encrypted = Base64Encoder.encode(sealed).decode("utf-8")
    api(
        "https://api.github.com/repos/%s/actions/secrets/%s" % (REPO, name),
        token,
        method="PUT",
        payload={"encrypted_value": encrypted, "key_id": pub["key_id"]},
    )
    print("  已写入 Secret: %s" % name)


def detect_provider(user, explicit):
    if explicit:
        return explicit
    domain = user.split("@")[-1].lower()
    for key in PROVIDERS:
        # key 是品牌名（qq/163/126/foxmail），域名是 key.com；按域名主干匹配
        if domain == key + ".com" or domain == key:
            return key
    return None


def main():
    ap = argparse.ArgumentParser(description="一键配置排查报告邮件 Secrets")
    ap.add_argument("--user", required=True, help="发件邮箱，如 12345@qq.com")
    ap.add_argument("--pass", dest="password", required=True, help="SMTP 授权码（不是登录密码）")
    ap.add_argument("--provider", choices=list(PROVIDERS), help="服务商，默认按邮箱后缀判断")
    ap.add_argument("--to", default=DEFAULT_TO, help="收件邮箱，默认 %s" % DEFAULT_TO)
    ap.add_argument("--from-name", default="理财看板排查", help="显示发件人名称")
    args = ap.parse_args()

    provider = detect_provider(args.user, args.provider)
    if not provider:
        print("无法识别邮箱服务商，请用 --provider 指定（qq/163/126/foxmail）。", file=sys.stderr)
        return 1
    cfg = PROVIDERS[provider]

    if not ensure_pynacl():
        return 1
    token = load_token()
    if not token:
        print("未找到 GitHub token，请设置 GH_TOKEN 环境变量或配置 git 凭据。", file=sys.stderr)
        return 1

    print("正在写入 %s 的邮件配置（收件：%s）…" % (args.user, args.to))
    try:
        pub = api("https://api.github.com/repos/%s/actions/secrets/public-key" % REPO, token)
        put_secret(token, "SMTP_HOST", cfg["host"], pub)
        put_secret(token, "SMTP_PORT", cfg["port"], pub)
        put_secret(token, "SMTP_USER", args.user, pub)
        put_secret(token, "SMTP_PASS", args.password, pub)
        put_secret(token, "MAIL_TO", args.to, pub)
        put_secret(token, "MAIL_FROM", args.from_name, pub)
    except Exception as exc:
        print("写入失败：%s" % repr(exc), file=sys.stderr)
        return 1

    print("\n全部完成！下次排查报告将自动发往 %s。" % args.to)
    print("提示：QQ 邮箱授权码是 16 位字符串，在「设置 → 账户 → POP3/IMAP/SMTP 服务」里开启后生成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
