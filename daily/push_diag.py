"""读取 Server酱 sendkey 类型与 API 完整返回，写入仓库供诊断（不含 key 明文）。"""
import json, os, re
from pathlib import Path
import requests

key = os.environ.get("SERVERCHAN_SENDKEY", "").strip()
out = {"key_len": len(key)}
if key.startswith("sctp"):
    out["key_type"] = "sctp (Server酱³/Turbo)"
elif key.startswith("SCT"):
    out["key_type"] = "SCT (Server酱 Turbo 旧前缀)"
elif key.startswith("scu"):
    out["key_type"] = "scu (Server酱旧版)"
else:
    out["key_type"] = "unknown prefix: " + key[:4]

# 只发一条诊断消息；若当日额度已满会返回 40001，同样是诊断信息
try:
    r = requests.post(f"https://sctapi.ftqq.com/{key}.send",
                      data={"title": "推送链路诊断 12-04", "desp": "如收到此条，说明微信通道正常。"},
                      timeout=30)
    out["http_status"] = r.status_code
    try:
        out["response"] = r.json()
    except Exception:
        out["response"] = r.text[:500]
except Exception as e:
    out["error"] = repr(e)

Path("daily/push_diag.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(out, ensure_ascii=False))
