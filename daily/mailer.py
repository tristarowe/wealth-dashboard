"""排查报告邮件推送（E233）。

2026-12-16 用户要求：取消排查报告的微信推送，改为邮件推送。
收益长图 / 新品预告仍走微信（见 notify.py），本模块只负责「排查报告」这一条。

设计要点：
- 与 notify.send() 同接口：send(title, desp) -> bool，失败返回 False、不抛异常，
  调用方沿用现有 _queue_pending 入队补推逻辑，无需改动控制流。
- 配置全部来自环境变量（GitHub Actions Secrets），密钥不落盘、不进版本库。
- 465 走 SMTP_SSL，其余端口（25/587）走 SMTP + starttls。
- desp 是 Server酱风格的 Markdown，转成 HTML + 纯文本双格式，兼容邮件客户端。
- 未配置或发送异常时只记日志返回 False，绝不阻断排查主流程。
"""
import html
import os
import re
import smtplib
import ssl
import sys
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

# 必需：缺任一即视为未配置，优雅跳过（不回退微信）
REQUIRED = ("SMTP_HOST", "SMTP_USER", "SMTP_PASS", "MAIL_TO")


def configured():
    """SMTP 配置是否齐全。MAIL_TO 支持逗号分隔多个收件人。"""
    return all(os.environ.get(k, "").strip() for k in REQUIRED)


def _cfg(name, default=""):
    return os.environ.get(name, default).strip()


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


def send(title, desp):
    """发送排查报告邮件。成功 True；未配置或失败 False（不抛异常）。"""
    if not configured():
        print("未配置 SMTP_HOST/SMTP_USER/SMTP_PASS/MAIL_TO，排查报告邮件跳过（不回退微信）",
              file=sys.stderr)
        return False

    host = _cfg("SMTP_HOST")
    port = int(_cfg("SMTP_PORT", "465") or 465)
    user = _cfg("SMTP_USER")
    password = _cfg("SMTP_PASS")
    mail_to = _cfg("MAIL_TO")
    from_name = _cfg("MAIL_FROM") or "理财看板排查"

    recipients = [x.strip() for x in re.split(r"[,;，；]", mail_to) if x.strip()]
    if not recipients:
        print("MAIL_TO 为空，排查报告邮件跳过", file=sys.stderr)
        return False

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
        print("排查报告邮件发送成功：%s -> %s" % (title[:32], ", ".join(recipients)))
        return True
    except Exception as exc:
        print("排查报告邮件发送失败：%s" % repr(exc), file=sys.stderr)
        return False


if __name__ == "__main__":
    # 本地自检：python daily/mailer.py --check 只打印配置状态，不发送
    print("SMTP 配置齐全：%s" % configured())
    print("收件人：%s" % ("、".join(x.strip() for x in re.split(r"[,;，；]", _cfg("MAIL_TO")) if x.strip()) or "未配置"))
