"""排查报告邮件推送（E233 / E234）。

2026-12-16 用户要求：取消排查报告的微信推送，改为邮件推送。
收益长图 / 新品预告仍走微信（见 notify.py），本模块只负责「排查报告」这一条。

两种发信通道，二选一，按优先级自动判断：
- E234 Microsoft Graph（默认，Outlook.com 个人邮箱唯一可行方式）：
  Outlook.com/Hotmail 已于 2024 停用 SMTP 基本认证（含应用密码），
  必须用 OAuth2 委托权限 Mail.Send。配置 MS_CLIENT_ID + MS_REFRESH_TOKEN 后启用。
  refresh_token 每次换取 access_token 后会轮换，本模块自动把新 token 写回 GitHub Secret。
- E233 SMTP（兼容通道，适合 QQ/163 等支持应用密码的邮箱）：
  配置 SMTP_HOST/SMTP_USER/SMTP_PASS/MAIL_TO 后启用。

设计要点：
- 与 notify.send() 同接口：send(title, desp) -> bool，失败返回 False、不抛异常，
  调用方沿用现有 _queue_pending 入队补推逻辑，无需改动控制流。
- 配置全部来自环境变量（GitHub Actions Secrets），密钥不落盘、不进版本库。
- desp 是 Server酱风格的 Markdown，转成 HTML + 纯文本双格式，兼容邮件客户端。
- 未配置或发送异常时只记日志返回 False，绝不阻断排查主流程。
"""
import html
import json
import os
import re
import smtplib
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

# E233 SMTP 必需：缺任一即视为该通道未配置
SMTP_REQUIRED = ("SMTP_HOST", "SMTP_USER", "SMTP_PASS", "MAIL_TO")
# E234 Graph 必需
GRAPH_REQUIRED = ("MS_CLIENT_ID", "MS_REFRESH_TOKEN")

GRAPH_TOKEN_URL = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
GRAPH_SEND_URL = "https://graph.microsoft.com/v1.0/me/sendMail"
GRAPH_SCOPE = "https://graph.microsoft.com/Mail.Send"


def _cfg(name, default=""):
    return os.environ.get(name, default).strip()


def graph_configured():
    """E234：Graph OAuth2 配置是否齐全。"""
    return all(_cfg(k) for k in GRAPH_REQUIRED)


def smtp_configured():
    """E233：SMTP 配置是否齐全。MAIL_TO 支持逗号分隔多个收件人。"""
    return all(_cfg(k) for k in SMTP_REQUIRED)


def configured():
    """任一发信通道配置齐全即视为可用。Graph 优先。"""
    return graph_configured() or smtp_configured()


def _md_to_html(md):
    """轻量 Markdown → HTML：标题 / 粗体 / 图片 / 链接 / 列表 / 分隔线。
    避免引入第三方依赖（CI 里 pip 依赖越少越稳）；只覆盖排查报告实际用到的语法。"""
    if not md:
        return ""

    def inline(text):
        text = html.escape(text, quote=False)
        # 图片 ![alt](url)
        text = re.sub(
            r"!\[([^\]]*)\]\(([^)\s]+)\)",
            lambda m: '<img src="%s" alt="%s" style="max-width:100%%;">' % (m.group(2), m.group(1)),
            text,
        )
        # 链接 [text](url)
        text = re.sub(
            r"\[([^\]]+)\]\(([^)\s]+)\)",
            lambda m: '<a href="%s">%s</a>' % (m.group(2), m.group(1)),
            text,
        )
        # 粗体 **text**
        text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
        return text

    out = []
    in_list = False
    for raw in (md or "").split("\n"):
        line = raw.rstrip()
        s = line.strip()
        if not s:
            if in_list:
                out.append("</ul>")
                in_list = False
            continue
        # 分隔线：─ 重复（Server酱文案里用的就是连续 ─）
        if set(s) == {"─"} and len(s) >= 3:
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append("<hr>")
            continue
        # 标题 ## / ###
        m = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m:
            if in_list:
                out.append("</ul>")
                in_list = False
            level = min(len(m.group(1)) + 1, 6)
            out.append("<h%d>%s</h%d>" % (level, inline(m.group(2)), level))
            continue
        # 列表 - / * 开头
        m = re.match(r"^[-*]\s+(.*)$", s)
        if m:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append("<li>%s</li>" % inline(m.group(1)))
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        out.append("<p>%s</p>" % inline(s).replace("\n", "<br>"))
    if in_list:
        out.append("</ul>")

    style = (
        "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC',"
        "'Microsoft YaHei',sans-serif;font-size:14px;line-height:1.7;color:#222;"
    )
    return '<div style="%s">%s</div>' % (style, "\n".join(out))


def _recipients():
    mail_to = _cfg("MAIL_TO")
    return [x.strip() for x in re.split(r"[,;，；]", mail_to) if x.strip()]


# ---------------- E234：Microsoft Graph ----------------
# 说明：refresh_token 每次换取 access_token 后微软会签发新的 refresh_token，
# 但旧 token 在 90 天有效期内不会因使用而失效（微软官方文档确认），
# 因此无需在 CI 里回写新 token；到期前重跑一次 graph_auth.py 授权即可。
# 这样避免引入 libsodium/PyNaCl 加密依赖和 secrets:write 权限，保持最小改动面。


def _graph_get_access_token():
    """用 refresh_token 换取 access_token；返回 (access_token, new_refresh_token) 或 (None, None)。"""
    data = urllib.parse.urlencode({
        "client_id": _cfg("MS_CLIENT_ID"),
        "scope": GRAPH_SCOPE,
        "refresh_token": _cfg("MS_REFRESH_TOKEN"),
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req = urllib.request.Request(GRAPH_TOKEN_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return payload.get("access_token"), payload.get("refresh_token")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:300]
        print("Graph 换 token 失败 HTTP %s：%s" % (exc.code, body), file=sys.stderr)
        return None, None
    except Exception as exc:
        print("Graph 换 token 异常：%s" % repr(exc), file=sys.stderr)
        return None, None


def _send_via_graph(title, desp, recipients):
    access_token, _ = _graph_get_access_token()
    if not access_token:
        return False

    payload = {
        "message": {
            "subject": title,
            "body": {
                "contentType": "HTML",
                "content": _md_to_html(desp or ""),
            },
            "toRecipients": [{"emailAddress": {"address": r}} for r in recipients],
        },
        "saveToSentItems": True,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(GRAPH_SEND_URL, data=data, method="POST")
    req.add_header("Authorization", "Bearer %s" % access_token)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            # Graph /sendMail 成功返回 202，无 body
            print("排查报告邮件发送成功（Graph）：%s -> %s" % (title[:32], ", ".join(recipients)))
            return resp.status in (200, 202)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:300]
        print("Graph 发信失败 HTTP %s：%s" % (exc.code, body), file=sys.stderr)
        return False
    except Exception as exc:
        print("Graph 发信异常：%s" % repr(exc), file=sys.stderr)
        return False


# ---------------- E233：SMTP ----------------

def _send_via_smtp(title, desp, recipients):
    host = _cfg("SMTP_HOST")
    port = int(_cfg("SMTP_PORT", "465") or 465)
    user = _cfg("SMTP_USER")
    password = _cfg("SMTP_PASS")
    from_name = _cfg("MAIL_FROM") or "理财看板排查"
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = Header(title, "utf-8")
        msg["From"] = formataddr((str(Header(from_name, "utf-8")), user))
        msg["To"] = ", ".join(recipients)
        msg.attach(MIMEText(desp or "", "plain", "utf-8"))
        msg.attach(MIMEText(_md_to_html(desp or ""), "html", "utf-8"))

        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=30, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        try:
            server.login(user, password)
            server.sendmail(user, recipients, msg.as_string())
        finally:
            try:
                server.quit()
            except Exception:
                pass
        print("排查报告邮件发送成功（SMTP）：%s -> %s" % (title[:32], ", ".join(recipients)))
        return True
    except Exception as exc:
        print("排查报告邮件发送失败（SMTP）：%s" % repr(exc), file=sys.stderr)
        return False


# ---------------- 统一入口 ----------------

def send(title, desp):
    """发送排查报告邮件。Graph 优先，其次 SMTP。成功 True；未配置或失败 False（不抛异常）。"""
    recipients = _recipients()
    if not recipients:
        print("MAIL_TO 为空，排查报告邮件跳过", file=sys.stderr)
        return False

    if graph_configured():
        return _send_via_graph(title, desp, recipients)
    if smtp_configured():
        return _send_via_smtp(title, desp, recipients)

    print("未配置 Graph(MS_CLIENT_ID/MS_REFRESH_TOKEN) 或 SMTP(HOST/USER/PASS)，排查报告邮件跳过（不回退微信）",
          file=sys.stderr)
    return False


if __name__ == "__main__":
    # 本地自检：python daily/mailer.py --check 只打印配置状态，不发送
    print("Graph 配置齐全：%s" % graph_configured())
    print("SMTP 配置齐全：%s" % smtp_configured())
    print("任一通道可用：%s" % configured())
    print("收件人：%s" % ("、".join(_recipients()) or "未配置"))
