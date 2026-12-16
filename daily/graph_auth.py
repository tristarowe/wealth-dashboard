"""一键授权 Outlook.com 邮箱给排查报告发信（E234）。

用 Microsoft 标识平台的「设备代码流」完成 OAuth2 委托授权：
用户在本机运行本脚本 → 脚本给出网址和验证码 → 用户在浏览器登录
trista_rowe@outlook.com 并输入验证码、同意 Mail.Send 权限 → 脚本自动拿到
refresh_token 并写入 GitHub 仓库 Secrets。之后每日排查报告即可全自动发信。

用法：
    python daily/graph_auth.py --client-id <Azure应用ID>

前置条件（用户一次性操作，约 3 分钟）：
    1. 打开 https://portal.azure.com → Microsoft Entra ID → 应用注册 → 新注册
    2. 名称随意（如 wealth-mailer）；支持的账户类型选「任何组织目录和个人 Microsoft 帐户」
       （即 Accounts in any organizational directory and personal Microsoft accounts）
    3. 重定向 URI 可留空；点「注册」
    4. 左侧「API 权限」→ 添加权限 → Microsoft Graph → 委托的权限 →
       勾选 Mail.Send、offline_access → 添加
    5. 复制「应用程序(客户端) ID」，作为 --client-id 参数传入

依赖：requests（已有）；写 GitHub Secret 需要 pynacl，脚本会按需自动安装。
密钥只在内存中使用并写入 GitHub Secrets，不落盘、不进版本库。
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TENANT = "consumers"  # 个人 Microsoft 账户（Outlook.com/Hotmail）
SCOPE = "offline_access Mail.Send"
DEVICE_CODE_URL = "https://login.microsoftonline.com/%s/oauth2/v2.0/devicecode" % TENANT
TOKEN_URL = "https://login.microsoftonline.com/%s/oauth2/v2.0/token" % TENANT
REPO = "tristarowe/wealth-dashboard"
DEFAULT_MAIL_TO = "trista_rowe@outlook.com"
POLL_INTERVAL = 5
POLL_TIMEOUT = 900  # 15 分钟，与 device_code 有效期一致


def _post_form(url, fields):
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")
        try:
            return json.loads(body)
        except Exception:
            return {"error": "http_error", "error_description": body[:300]}


def ensure_pynacl():
    """写 GitHub Secret 需要 PyNaCl 做 sealed box 加密；缺则自动安装。"""
    try:
        import nacl.public  # noqa: F401
        from nacl.encoding import Base64Encoder  # noqa: F401
        return True
    except ImportError:
        print("正在安装依赖 pynacl（仅用于加密写入 GitHub Secret）…", file=sys.stderr)
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "pynacl"])
            return True
        except Exception as exc:
            print("pynacl 安装失败：%s" % repr(exc), file=sys.stderr)
            return False


def load_github_token():
    """优先环境变量，其次本地 git 凭据里的 GitHub token。"""
    tok = os.environ.get("GH_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        return tok
    cred = os.path.join(os.path.dirname(__file__), "..", ".git", "git-credentials")
    try:
        import re
        text = open(cred, encoding="utf-8").read()
        m = re.search(r"(gh[pous]_[A-Za-z0-9]+)", text)
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def github_put_secret(token, name, value):
    """用仓库公钥 + libsodium sealed box 加密后写入 Actions Secret。"""
    if not ensure_pynacl():
        return False
    from nacl.public import SealedBox
    from nacl.encoding import Base64Encoder

    headers = {
        "Authorization": "Bearer %s" % token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "wealth-mailer-auth",
    }

    def api(url, method="GET", payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        for k, v in headers.items():
            req.add_header(k, v)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        key_info = api("https://api.github.com/repos/%s/actions/secrets/public-key" % REPO)
        pub = base64.b64decode(key_info["key"])
        sealed = SealedBox(pub).encrypt(value.encode("utf-8"))
        encrypted = Base64Encoder.encode(sealed).decode("utf-8")
        api(
            "https://api.github.com/repos/%s/actions/secrets/%s" % (REPO, name),
            method="PUT",
            payload={"encrypted_value": encrypted, "key_id": key_info["key_id"]},
        )
        print("  已写入 Secret: %s" % name)
        return True
    except urllib.error.HTTPError as exc:
        print("  写入 Secret %s 失败：HTTP %s %s" % (name, exc.code, exc.read().decode("utf-8", "ignore")[:200]),
              file=sys.stderr)
        return False
    except Exception as exc:
        print("  写入 Secret %s 异常：%s" % (name, repr(exc)), file=sys.stderr)
        return False


def main():
    ap = argparse.ArgumentParser(description="授权 Outlook.com 邮箱给排查报告发信")
    ap.add_argument("--client-id", required=True, help="Azure 应用的应用程序(客户端) ID")
    ap.add_argument("--mail-to", default=DEFAULT_MAIL_TO, help="收件邮箱，默认 %s" % DEFAULT_MAIL_TO)
    args = ap.parse_args()

    print("=" * 60)
    print("Outlook 邮箱 OAuth2 授权（设备代码流）")
    print("=" * 60)

    # 1. 请求设备代码
    resp = _post_form(DEVICE_CODE_URL, {"client_id": args.client_id, "scope": SCOPE})
    if "device_code" not in resp:
        print("获取设备代码失败：%s" % json.dumps(resp, ensure_ascii=False), file=sys.stderr)
        return 1

    user_code = resp["user_code"]
    verification_uri = resp.get("verification_uri", "https://microsoft.com/devicelogin")
    expires = int(resp.get("expires_in", POLL_TIMEOUT))
    print("\n请在浏览器打开：%s" % verification_uri)
    print("输入验证码：%s" % user_code)
    print("用 trista_rowe@outlook.com 登录，并同意发送邮件(Mail.Send)权限。")
    print("（验证码 %s 分钟内有效）\n" % (expires // 60))

    # 尝试自动打开浏览器
    try:
        import webbrowser
        webbrowser.open(verification_uri)
    except Exception:
        pass

    # 2. 轮询换取 token
    deadline = time.time() + min(expires, POLL_TIMEOUT)
    token = None
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        r = _post_form(TOKEN_URL, {
            "client_id": args.client_id,
            "device_code": resp["device_code"],
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        })
        if "access_token" in r and "refresh_token" in r:
            token = r
            break
        err = r.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            time.sleep(5)
            continue
        if err in ("expired_token", "access_denied"):
            print("授权失败或被拒绝：%s" % err, file=sys.stderr)
            return 1
        if err and err not in ("invalid_client",):
            print("等待授权中…（%s）" % err, file=sys.stderr)
            continue
    if not token:
        print("授权超时，请重新运行本脚本。", file=sys.stderr)
        return 1

    # 3. 写入 GitHub Secrets
    print("\n授权成功！正在写入仓库 Secrets…")
    gh = load_github_token()
    if not gh:
        print("未找到 GitHub token。请手动把下面两个值添加到仓库 Secrets：", file=sys.stderr)
        print("  MS_CLIENT_ID = %s" % args.client_id)
        print("  MS_REFRESH_TOKEN = %s" % token["refresh_token"])
        print("  MAIL_TO = %s" % args.mail_to)
        return 1

    ok1 = github_put_secret(gh, "MS_CLIENT_ID", args.client_id)
    ok2 = github_put_secret(gh, "MS_REFRESH_TOKEN", token["refresh_token"])
    ok3 = github_put_secret(gh, "MAIL_TO", args.mail_to)
    if ok1 and ok2 and ok3:
        print("\n全部完成！排查报告将自动发往 %s。" % args.mail_to)
        print("refresh_token 有效期约 90 天，到期前重跑本脚本一次即可（无需重新注册应用）。")
        return 0
    print("\n部分 Secret 写入失败，请按上面的提示手动补齐。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
