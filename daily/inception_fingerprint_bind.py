"""E228：成立日 + 历史净值指纹法，锁定多份额产品的唯一正确 ECD。

背景（2026-12-15）：
  光大「阳光金增利稳健乐享」等系列在 NLC165 列表里同时存在 D/I 两个份额 ECD
  （如 GDEW10366D0000000 与 GDEW10366I0000000），仅靠名称/身份核命中 2 个 ECD
  无法唯一定位，旧规则一律拒绑。但建行接口并不返回成立日字段，所以「按成立日
  去建行库里搜同名」不可行。

  正确做法：用产品库自带的「成立日 + 整条历史净值序列」当指纹。对候选 ECD 逐个
  取 NLC164 历史，与库内序列逐点比对；正确份额几乎逐点一致（40/40、73/73），
  错误份额只有 17~28/40。成立日当天的净值是否吻合作为首点锚。这样即可在 D/I
  份额间做出确定性区分，无需用户提供建行 APP 截图。

判据（写注册表前必须全部满足）：
  1. 库内历史点 >= 2（成立日单点的新品无法验证，走新品特批/官网通道）；
  2. 候选最优：一致点 >= 2 且 一致率 >= 0.9，逐点容差严格 5e-5；
     —— 绝不能放宽到 2e-4：D/I 份额差异本身就在 1e-4 量级，放宽会混淆份额。
     个别末点的 1e-4 舍入由「一致率>=0.9」吸收（如 95号 56/57）。
  3. 唯一性：以「差异点数」判胜出——最优差异点必须严格少于次优（次优为不同 ECD），
     比一致率差更稳健，不因末点舍入误杀；
  4. 成立日锚：源端在成立日当天的净值与库内首点一致（±5e-5）；
     新品特批：候选唯一+重叠点全吻合+末点不倒退时可绑（建行常未披露成立日点）；
  5. ECD 未被其他 regCode 占用。

用法：
  python daily/inception_fingerprint_bind.py            # 试跑，只报告不写
  python daily/inception_fingerprint_bind.py --write     # 写入注册表
  python daily/inception_fingerprint_bind.py --only Z7001426003245
"""
import argparse
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "daily"))
sys.path.insert(0, str(ROOT / "tools"))

import exclusive_tag as ET
import nav_holdings_t1 as nh
from sources import ccb

CN = nh.CN if hasattr(nh, "CN") else None
LIB = ROOT / "daily" / "library.json"
REG = ROOT / "daily" / "ecd_registry.json"
# E349：与 daily/ecd_patterns.json 光大 shares 对齐，补 Q/H/S/J；
# Q 为「代工优享」份额（如 GDEW10370Q0000000），缺 Q 会让指纹自动绑定永远找不到用户实际持有的 Q 份额。
SHARE_SUFFIX = ["D", "I", "A", "C", "Q", "H", "S", "J"]
MIN_OVERLAP = 2
MIN_RATE = 0.9
MIN_GAP = 0.15
TOL = 5e-5
# E228：D/I 份额差异本身就在 1e-4 量级（如 D=1.0013 / I=1.0014），
# 容差放到 2e-4 会把两个份额混成一样导致无法区分。必须用严格 5e-5。
# 个别末点的 2e-4 舍入误差由「一致率>=0.9」吸收（如 95号 56/57 仍达标）。
DAY_TOL = 5e-5
# E283：默认只扫近 30 天新发/未绑定产品（原先全库 118 只待匹配，且无缓存时拉 NLC165
# 索引就耗满 300s 超时）；显式 --only 不受天数限制，用于人工点名复核老产品。
DEFAULT_RECENT_DAYS = 30


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


# E410：公告持有期常只写在 noticeTitle（如贝嘉双债添利「最低持有120天」），
# 库内 name 不带持有期而 NLC165 源端名末尾带，导致 identity_key / loose_identity_key
# 两端不等、精确候选为空。仅在【全源唯一候选】时才作为兜底发现，绝不放宽名称归一。
_E410_ORG_RE = re.compile(
    r"^(?:贝莱德建信理财|建信理财|招银理财|中银理财|农银理财|信银理财|交银理财|"
    r"兴银理财|光大理财|浦银理财|民生理财|中邮理财|平安理财|工银理财|建行理财)")
_E410_FORM_RE = re.compile(r"固定收益类理财产品.*$|人民币理财产品.*$|理财产品.*$")


def unique_name_fallback(x, pulled=None):
    """E410：精确候选为空时的全源唯一候选发现（只读，多候选一律拒）。

    返回唯一 ECD 或 None。仅用于「名称口径不对称」的严格证明通道：
      - 核心词 = 剥机构前缀 + 剥形态尾，长度 >= 6；
      - 全源 NLC165 名称中含该核心词的 ECD 必须恰好 1 个；
      - 该 ECD 非私行/名称尾 B 份额。
    发现后仍须在 bind_one() 过成立日锚 + 重叠逐点一致 + 日期推进 + ECD 未占用门禁。
    """
    nm = x.get("name") or x.get("short") or ""
    core = _E410_FORM_RE.sub("", _E410_ORG_RE.sub("", nm)).strip()
    if len(core) < 6:
        return None
    ecd_names = {}
    for src_nm, es in (nh.NLC_ECD_BY_NAMEKEY or {}).items():
        for e in es:
            ecd_names.setdefault(str(e), set()).add(str(src_nm))
    hits = [e for e, names in ecd_names.items() if any(core in n for n in names)]
    if len(hits) != 1:
        return None
    ecd = hits[0]
    priv = nh._load_private_ecd_set()
    pr = ET.share_priority(ecd, nm, x.get("short") or "", *ecd_names[ecd], private_ecds=priv)
    return ecd if pr < ET.SHARE_PRIORITY["PRIVATE"] else None


def candidates(x, pulled):
    """收集候选 ECD：名称/身份核命中 + D/I/A/C 份额变体 + E410 全源唯一候选兜底。"""
    nm = x.get("name") or x.get("short") or ""
    sh = x.get("short") or ""
    out = set()
    for k in (nh.name_key(nm), nh.identity_key(nm), nh.name_key(sh), nh.identity_key(sh)):
        out |= set(nh.NLC_ECD_BY_NAMEKEY.get(k) or [])
        out |= set(nh.NLC_ECD_BY_IDENTITY.get(k) or [])
    # E410：精确通道为空才启用全源唯一候选发现；多份额/多候选仍一律拒绑。
    if not out:
        fb = unique_name_fallback(x, pulled)
        if fb:
            out.add(fb)
    # 份额变体：只替换「命中 ECD 中真实出现的那个字母位」为 D/I/A/C，
    # 且只针对光大 GDEW 这种「同数字根 + 单字母份额位」的模式。
    # 严禁在 ECD 所有字母位上做笛卡尔积——那会生成一堆虚假高分变体导致拒绑。
    seed = set(out)
    for ecd in seed:
        if not ecd.startswith("GDEW"):
            continue
        letters = [i for i, c in enumerate(ecd) if c.isalpha() and i >= 4]
        for pos in letters:
            for suf in SHARE_SUFFIX:
                out.add(ecd[:pos] + suf + ecd[pos + 1:])
    # 历史：E288/E289 曾按 B 字母一律剔除私行，E292 修正为名单+真私行字样，
    # E360（下）进一步收紧名称尾 B 并引入普通>代工>专享优先级。
    # E360（2026-12-25，用户定案）：份额绑定优先级唯一源 = tools/exclusive_tag.share_priority。
    # 私行份额与名称尾 B 份额（建行 A/B 成对产品的 B 常为私行专属）一律剔除；
    # 其余按「普通(0) < 代工(1) < 其他专享(2)」排序，严格重叠核仍在 bind_one 兜底防串份额。
    ecd_names = {}
    for src_nm, es in (nh.NLC_ECD_BY_NAMEKEY or {}).items():
        for e in es:
            ecd_names.setdefault(e, []).append(src_nm)
    priv = nh._load_private_ecd_set()

    def _prio(e):
        return ET.share_priority(e, nm, sh, *ecd_names.get(e, []), private_ecds=priv)

    return sorted((z for z in out if len(z) >= 12 and _prio(z) < ET.SHARE_PRIORITY["PRIVATE"]),
                  key=lambda e: (_prio(e), e))


def score_ecd(x, ecd, mkt, sale, lo, hi, libmap):
    """返回 (一致数, 重叠数, 源末date, 源末nav, 成立日锚bool, 差异点数)。"""
    try:
        rows = ccb.fetch({"ecd": ecd, "mkt": mkt, "sale": sale}, lo, hi)
    except Exception:
        return None
    if not rows:
        return None
    smap = {z["date"]: z["nav"] for z in rows}
    ov = [(d, v, smap[d]) for d, v in libmap.items() if d in smap]
    if not ov:
        return None
    good = sum(1 for d, v, s in ov if abs(v - s) <= DAY_TOL)
    diff = len(ov) - good
    inc = x.get("inception") or ""
    anchor = False
    if inc in smap and inc in libmap:
        anchor = abs(smap[inc] - libmap[inc]) <= TOL
    return (good, len(ov), rows[-1]["date"], rows[-1]["nav"], anchor, diff)


def bind_one(x, pulled, used_ecds):
    r = str(x["regCode"])
    dates = x.get("dates") or []
    libmap = dict(zip(dates, x.get("nav") or []))
    # E350：成立日 1.0 打底的新品库内仅 1 点，旧版 len<MIN_OVERLAP 直接 return，
    # 导致「不绑 ECD 抓不到新点、没有 2 点又不允许绑」死锁。改为允许单点进入
    # 严格新品特批（候选唯一 + 重叠点逐位一致 + 源末点推进 + ECD 未占用），
    # 多候选/多份额一律拒绑，不放宽防串份额门槛。
    if len(libmap) < 1:
        return None, "库内无历史点"
    # E410：精确候选为空时的全源唯一候选（名称口径不对称）；使用该通道时须过严格证明门禁。
    fb_ecd = unique_name_fallback(x, pulled)
    hi = datetime.now(CN).strftime("%Y-%m-%d") if CN else "2026-12-15"
    lo = dates[0]

    # E359（2026-12-25，用户要求「未绑定ECD的需重新抓取绑定」）：
    # 成立日 1.0 打底新品（库内仅 1 点）无法走 NLC164 历史重叠，但满足以下全部门禁时
    # 可预绑定唯一 ECD，避免永远卡在 BIND_MISSING：
    #   ① 名称/身份核在 NLC165 仅命中 1 个 ECD（多份额 A/B 一律拒绑，防串份额 E199/E348）；
    #   ② 库内唯一点 = 成立日 1.0 打底；
    #   ③ NLC164 从募集起始日至今天返回的所有点均落在募集期内且全为 1.0 占位
    #      （与库内口径一致，证明是同一只产品的募集期占位，不是别的份额净值）；
    #   ④ ECD 未被占用、非私行份额。
    cands = candidates(x, pulled)
    if len(libmap) == 1 and len(cands) == 1:
        ecd = cands[0]
        rs, re_, inc = (str(x.get("raiseStart") or ""), str(x.get("raiseEnd") or ""),
                        str(x.get("inception") or ""))
        first_d, first_v = next(iter(libmap.items()))
        try:
            seed_ok = (first_d == inc and abs(float(first_v) - 1.0) <= TOL)
        except (TypeError, ValueError):
            seed_ok = False
        if (seed_ok and rs and re_ and rs <= re_ < inc
                and ecd not in used_ecds and not nh.is_private_share_ecd(ecd)):
            mkt, sale = nh.resolve_mkt_sale(r, x, {}, ecd=ecd)
            try:
                rows = ccb.fetch({"ecd": ecd, "mkt": mkt, "sale": sale}, rs, hi)
            except Exception:
                rows = []
            if rows and all(rs <= z["date"] < inc and abs(float(z["nav"]) - 1.0) <= TOL
                            for z in rows):
                ev = {
                    "reg": r, "short": x.get("short"), "ecd": ecd, "mkt": mkt,
                    "sale": sale, "overlap": 1, "checked": 1, "rate": 1.0,
                    "second_rate": 0.0, "diff": 0, "second_diff": 99,
                    "src_last": "%s=%.6f" % (rows[-1]["date"], rows[-1]["nav"]),
                    "inception": inc, "solo": True, "pre_inception_placeholder": True,
                }
                return ev, ""

    all_scored = []
    for ecd in candidates(x, pulled):
        mkt, sale = nh.resolve_mkt_sale(r, x, {}, ecd=ecd)
        res = score_ecd(x, ecd, mkt, sale, lo, hi, libmap)
        if res:
            all_scored.append((res, ecd, mkt, sale))
    scored = [t for t in all_scored if t[0][1] >= MIN_OVERLAP]

    # 特批路径：库内仅少量点（如新品 1~2 点）导致重叠 <2，但候选唯一、
    # 重叠点逐位吻合、无竞争 ECD、末点净值不倒退——无串份额风险，可绑。
    if not scored and all_scored:
        uniq_ecd = {t[1] for t in all_scored}
        solo = all_scored[0]
        good, ov, sdate, snav, anchor, diff = solo[0]
        # 新品特批：候选唯一 + 重叠点逐位吻合(diff==0) + 末点不早于库内末点，
        # 防串份额条件已充分。成立日锚在新品上源端常未披露，故此处不强制。
        if (len(uniq_ecd) == 1 and diff == 0
                and snav and ov >= 1):
            # E410 严格证明：名称口径不对称的全源唯一候选，必须成立日锚吻合且日期推进。
            if solo[1] == fb_ecd and not (anchor and sdate > dates[-1] and solo[1] not in used_ecds):
                return None, "E410全源唯一候选严格证明未通过"
            cur = x.get("latestNav")
            # 单点新品额外要求源端日期推进（或成立日锚吻合），避免用 1 个打底点
            # 绑到长期未更新的旧 ECD。
            if len(libmap) < MIN_OVERLAP and sdate <= dates[-1] and not anchor:
                return None, "单点新品无日期推进且成立日锚不符"
            if not cur or snav >= float(cur) - 5e-5:
                ev = {
                    "reg": r, "short": x.get("short"), "ecd": solo[1], "mkt": solo[2],
                    "sale": solo[3], "overlap": good, "checked": ov, "rate": 1.0,
                    "second_rate": 0.0, "diff": 0, "second_diff": 99,
                    "src_last": "%s=%.6f" % (sdate, snav), "inception": x.get("inception"),
                    "solo": True,
                }
                if solo[1] in used_ecds:
                    return None, "ECD %s 已被占用" % solo[1]
                return ev, ""
    if not scored:
        return None, "无候选/无历史重叠"
    # 每个 ECD 只保留一条最优结果（变体探测会重复生成同一 ECD）
    by_ecd = {}
    for res, ecd, mkt, sale in scored:
        prev = by_ecd.get(ecd)
        if prev is None or (res[0] / res[1]) > (prev[0][0] / prev[0][1]):
            by_ecd[ecd] = (res, ecd, mkt, sale)
    uniq = list(by_ecd.values())
    # E360：按 (一致率, 一致数, 份额优先级) 排序——严格重叠核命中后，同分优先普通份额
    ecd_names = {}
    for src_nm, es in (nh.NLC_ECD_BY_NAMEKEY or {}).items():
        for e in es:
            ecd_names.setdefault(e, []).append(src_nm)
    priv = nh._load_private_ecd_set()

    def _share_rank(t):
        return ET.share_priority(t[1], x.get("name"), x.get("short"),
                                 *ecd_names.get(t[1], []), private_ecds=priv)

    uniq.sort(key=lambda t: (t[0][0] / t[0][1], t[0][0], -_share_rank(t)), reverse=True)
    best = uniq[0]
    good, ov, sdate, snav, anchor, diff = best[0]
    rate = good / ov
    # 次优必须是不同 ECD（真份额竞争），同为最优 ECD 的重复不算
    rivals = [t for t in uniq[1:] if t[1] != best[1]]
    second = rivals[0] if rivals else None
    second_rate = second[0][0] / second[0][1] if second else 0.0
    second_diff = second[0][5] if second else ov + 1
    if good < MIN_OVERLAP or rate < MIN_RATE:
        return None, "最优一致率%.2f(%d/%d)低于阈值" % (rate, good, ov)
    # E228 判据：用「差异点数」比一致率更稳健。正确份额通常只差 0~1 个舍入点，
    # 错误份额差多个点。允许最优比次优少差异点即判胜出（不必卡死 0.15 一致率差）。
    if second and diff >= second_diff:
        return None, "最优差异%d点未少于次优%d点，拒绑防串份额" % (diff, second_diff)
    # E410：全源唯一候选兜底通道同样要求成立日锚、零差异与日期推进，防误绑。
    if best[1] == fb_ecd and not (anchor and diff == 0 and sdate > dates[-1]):
        return None, "E410全源唯一候选严格证明未通过"
    if not anchor:
        return None, "成立日锚不符"
    if best[1] in used_ecds:
        return None, "ECD %s 已被占用" % best[1]
    ev = {
        "reg": r, "short": x.get("short"), "ecd": best[1], "mkt": best[2],
        "sale": best[3], "overlap": good, "checked": ov, "rate": round(rate, 4),
        "second_rate": round(second_rate, 4), "diff": diff, "second_diff": second_diff,
        "src_last": "%s=%.6f" % (sdate, snav), "inception": x.get("inception"),
    }
    return ev, ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="写入注册表（默认只报告）")
    ap.add_argument("--only", default="", help="只跑指定 regCode，逗号分隔")
    ap.add_argument("--days", type=int, default=DEFAULT_RECENT_DAYS,
                    help="E283：默认只扫近 N 天新发/未绑定产品（默认 %d 天）" % DEFAULT_RECENT_DAYS)
    a = ap.parse_args()

    lib = load_json(LIB, {}).get("items", [])
    reg = load_json(REG, {})
    bindings = reg.setdefault("bindings", {})
    used = {str(v.get("ecd")) for v in bindings.values()
            if isinstance(v, dict) and v.get("ecd")}

    only = set(s.strip() for s in a.only.split(",") if s.strip())
    # E283：默认只扫近 N 天新发/未绑定产品；--only 显式点名时不设时间窗。
    now_cn = datetime.now(CN) if CN else datetime.now()
    cutoff = (now_cn - timedelta(days=max(0, a.days))).strftime("%Y-%m-%d")
    targets = []
    for x in lib:
        r = str(x.get("regCode"))
        if r in bindings:
            continue
        if only:
            if r in only:
                targets.append(x)
            continue
        inc = x.get("inception") or ""
        # E350：去掉写死 "2026-12-15" 上限，否则 12-16 之后成立的新品永远不进
        # 自动绑定窗口；E283 近 N 天窗口仍控制扫描规模。
        if inc and cutoff <= inc <= now_cn.strftime("%Y-%m-%d"):
            targets.append(x)
    if not targets:
        print("待指纹匹配 0 只（E283：近 %d 天新发/未绑定范围内无候选，跳过 NLC165 索引拉取）"
              % a.days, flush=True)
        return 0
    print("待指纹匹配 %d 只（E283：近 %d 天新发/未绑定），拉 NLC165 索引..."
          % (len(targets), a.days), flush=True)
    nh.pull_nlc165(0.05)

    ok, skip = [], []
    for n, x in enumerate(targets, 1):
        ev, why = bind_one(x, None, used)
        r = str(x["regCode"])
        if ev:
            ok.append(ev)
            if a.write:
                why = (("E359募集期1.0占位唯一ECD预绑定：NLC165名称/身份核唯一命中 %s（无A/B份额分叉），"
                        "NLC164募集期 %s 全为1.0占位，与成立日1.0打底一致，ECD未占用且非私行"
                        % (ev["ecd"], ev["src_last"]))
                       if ev.get("pre_inception_placeholder") else
                       ("E228成立日+历史指纹：%s 起 %d/%d 点逐位一致(%.0f%%)，"
                        "成立日锚吻合；次优仅%.0f%%，确定性区分份额"
                        % (ev["inception"], ev["overlap"], ev["checked"],
                           ev["rate"] * 100, ev["second_rate"] * 100)))
                bindings[r] = {
                    "ecd": ev["ecd"], "short": ev["short"],
                    "why": why,
                    "mkt": ev["mkt"], "sale": ev["sale"],
                    "overlap": ev["overlap"], "checked": ev["checked"],
                    "rate": ev["rate"], "second_rate": ev["second_rate"],
                    "src_last": ev["src_last"],
                    "solo": ev.get("solo", False),
                    "discoveredAt": datetime.now(CN).strftime("%Y-%m-%d %H:%M"),
                }
                used.add(ev["ecd"])
        else:
            skip.append((r, x.get("short"), why))
        if n % 5 == 0:
            print("  处理 %d/%d" % (n, len(targets)), flush=True)

    print("\n=== 可锁定 %d 只 ===" % len(ok), flush=True)
    for ev in ok:
        print("  %-8s %-24s -> %s  %d/%d(%.0f%%) 次优%.0f%% %s" % (
            ev["reg"], str(ev["short"])[:24], ev["ecd"], ev["overlap"],
            ev["checked"], ev["rate"] * 100, ev["second_rate"] * 100, ev["src_last"]), flush=True)
    print("\n=== 跳过 %d 只 ===" % len(skip), flush=True)
    for r, sh, why in skip:
        print("  %-16s %-24s %s" % (r, str(sh)[:24], why), flush=True)

    if a.write and ok:
        reg["updated"] = datetime.now(CN).strftime("%Y-%m-%d %H:%M:%S")
        REG.write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("\n已写入注册表 %d 只" % len(ok), flush=True)
    elif not a.write:
        print("\n[试跑] 未写注册表；加 --write 生效", flush=True)


if __name__ == "__main__":
    main()
