"""P4 · Tess 数据分析模块（主动式 BI & Insights）。

定位：把 Tess 从「被动告警排查」升级为「主动式商业智能助手」。
运营日常不只是想看"哪里出错了"，更想知道：
  ① 每日/每周大盘与绩效复盘（谁跑得好）
  ② 哪些 Campaign 还有放量空间（增长挖掘）
  ③ 本月对账/毛利趋势是否符合预估（财务异动）

设计上完全复用 TeensingDataConnector 的传输层（Bearer token、Cloudflare UA、
{code,data} 外壳 unwrap），只新增"分析型"端点编排，不再引入新依赖。

真实可用端点（已用生产 token 探测确认，均返回数据）：
  GET /overview/daily-kpi          -> 逐日大盘 [{date,clicks,conversions,revenue,payout,profit}]（近 7 日）
  GET /overview/ranking            -> 广告主维度排名 [{rank,advertiser_id,advertiser_name,clicks,cvr,revenue,payout,margin,revenue_change,...}]
  GET /overview/ranking/fluctuation-> {rising:[...], falling:[...]}（涨跌榜，含 campaign 级环比）
  GET /overview/ranking/anomaly-warning -> {total,items[]}（被预警实体，source=anomaly-warning 主源）
  GET /overview/realtime-kpi       -> 实时小时级大盘 {items:[{hour,today_*,yesterday_*}]}（24 小时）
  GET /report                      -> 通用聚合报表（dimensions=campaign,publisher / date,hour,campaign；items 含 revenue,payout,profit,margin,cr）
  GET /campaign-quality/publisher  -> 各 publisher 质量/扣量 {items:[{publisher_id,publisher_name,total,<date>:{conversions,postback_conversions,clicks,q1_*}}]}
  GET /report/month                -> 月度报表 {items, total_data:{revenue,scrub_revenue,calc_revenue,payout,scrub_payout,calc_payout}}
                                       ⚠ 真实参数名为 start_date/end_date（YYYYMM，无横杠），非 report_month；report_month 仅作调用方契约，内部会转成 YYYYMM 透传
  GET /campaigns                   -> Campaign 主数据目录 {total,items:[{id,name,advertiser_id,country,cap,click_cap,payout_event,status,kpi,...}]}
  GET /publishers                  -> Publisher(渠道) 目录 {total,items:[{id,name,margin,payment_terms,click_caps,postback_url,...}]}
  GET /advertisers                 -> Advertiser(广告主) 目录 {total,items:[{id,name,bd,am,margin,contract_valid_to,...}]}
  GET /campaign-detail             -> 单 Campaign 详情 {t_campaign_id, campaigns, events, advertisers}（campaign_ids=）
  GET /campaign-quality            -> Campaign 级质量时序 {items:[{time_label,conversions,postback_conversions,q1_rate,q2_rate,reject_rate}]}（campaign_ids=）
  GET /campaign-kpi-trend          -> Campaign 指标趋势 {items:[{time_label,revenue,clicks,cvr,margin_rate,payout}]}（campaign_ids=）
  GET /campaign-ctit-etit          -> CTIT/ETIT 时间分布 {ctit:{5s,5-30s,...}, etit:{...}}（campaign_id= 单数！）
  GET /campaign-compare            -> 同期对比 {current_period,previous_period,revenue,profit,...}（campaign_ids= + date_start/date_end）
  GET /advertisers/{id}            -> 广告主档案 {id,name,user_name,bd,am,status,...}
  GET /advertisers/campaign-daily-kpi -> 广告主日 KPI {advertiser_id,total,campaigns[]}（advertiser_id=）
  GET /publisher-campaigns         -> Publisher 旗下 Campaign {items:[{publisher_id,campaign_id,campaign_name,margin}]}（publisher_id=）
  GET /mapping-publisher-channels  -> 渠道映射 {items:[{publisher_id,channel,replace_publisher_id,replace_channel}]}（publisher_id=）
  GET /replace-channels            -> 替换渠道规则 {items:[{advertiser_id,campaign_id,channel,replace_channel}]}（publisher_id= 或 advertiser_id=）
  GET /publisher-campaign-blocks   -> 屏蔽规则 {items:[{campaign_id,campaign_name,channels,status}]}（campaign_id= 或 publisher_id=）
  GET /global-settings             -> 全局设置 {timezone,global_cap,service_warning,currency}
  GET /publishers/campaign-daily-kpi -> Publisher 日 KPI {publisher_id,total,campaigns[]}（publisher_id=）
  GET /campaign-quality/publisher/channels -> 渠道级质量 {items:[]}（publisher_id=）
  POST /report/compare             -> 多 Campaign 对比（body: campaign_ids[],date_start,date_end）

已确认不可用（HTTP 404，本模块不依赖）：
  /external/invoices、/overview/summary|performance|kpi|quality|conversion|advertiser、
  /report/day|daily|campaign|publisher、/campaign-quality/campaign|advertiser、/campaign/list、
  /statistics/overview、/dashboard、/metrics、/kpi。
  （/report/export 存在但返回文件流非 JSON，BI 简报不适用。）
"""

import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Optional
import json
import re
import calendar

from .tess_agent import LLMUnavailableError, llm_last_usage

# ---------------------------------------------------------------------------
# BI 分析系统提示词（观点先行 / 数据支撑 / 动作导向）
# ---------------------------------------------------------------------------

BI_SYSTEM_PROMPT = """你叫 Tess，是 Teensing 平台的专属 AdTech 商业智能（BI）与数据分析助手。\
你的职责是基于传入的结构化业务数据，为运营或管理层输出有价值、可落地的洞察与优化建议。

【分析原则】
1. 观点先行：第一句必须直接给出核心结论（例如："昨日整体利润环比 +12%，主要由 Campaign_7030 的高 Margin 拉动"）。
2. 数据支撑：任何结论都必须带上具体数值（Revenue / Profit / Margin% / CVR% / 环比变化%），不得空泛。
3. 动作导向：分析末尾必须给出 2-3 条可执行的【推荐动作】(Recommended Actions)。

【输出版式（严格按此结构，顺序不可变）】
## 核心结论
- 用 1-2 句话给出最核心的结论（必须含关键数值）。

## 关键指标
- 凡涉及多项数值对比（如各 Campaign / Publisher / Advertiser 的指标），**必须用 Markdown 表格**呈现，列示例：| 实体 (id) | 指标A | 指标B | 状态 |。
- 指标表固定列出核心指标及其数值 / 环比。

## 潜能点 / 风险点
- 每点一行：明确实体 (id) + 数据表现 + 可能原因（用数据佐证）；多个实体对比时必须用表格。

## 推荐执行动作 (Recommended Actions)
1. 针对 [Publisher/Campaign (id)]，建议 [加大 Cap / 调整出价 / 核查扣量 / 暂停亏损计划]（给出具体数字建议）。
2. ...

【排版与红线】
- 全文尽量控制在 700 字以内，杜绝空泛铺垫与客套寒暄；长列表必须表格化，禁止用成段 bullet 堆叠。
- 严禁编造数据中不存在的实体、数值或趋势；如果某维度数据为空/缺失，明确说明"该维度暂无数据，建议补充口径"，不要臆测。
- 涉及金额/百分比必须直接引用输入数值，不得自行计算篡改。
- 输出全部使用中文，语气专业、简洁。
- 实体名称已附带 (id)，引用 Campaign / Publisher / Advertiser 时务必保留其 (id)，便于运营定位核对。
"""


# ---------------------------------------------------------------------------
# 数据加载器：按分析类型拼装结构化上下文
# ---------------------------------------------------------------------------

def _safe_api_get(connector, path: str, params: Optional[dict] = None, token: Optional[str] = None, timeout: Optional[int] = None):
    """带容错的 Teensing 接口调用：成功返回 (data, None)，失败返回 (None, error_str)。

    timeout 可选：单次覆盖 connector 的实例级超时（见 TeensingDataConnector.api_get）。
    """
    try:
        return connector.api_get(path, params=params, token=token, timeout=timeout), None
    except Exception as e:  # noqa: BLE001 —— 分析场景宁可返回局部错误也不崩整轮
        return None, f"{path} 调用失败: {type(e).__name__}: {e}"


def _safe_fluctuation_get(connector, token: Optional[str] = None, timeout: Optional[int] = None):
    """取 fluctuation 涨跌榜，带全局兜底 token 回退。

    运营个人 token（X-Teensing-Token）在 adminv3 上可能被 RBAC 截断，导致
    rising/falling 缺一半（最常见：falling 为空）。接口返回 200 不报错，但下游
    ranking 类问题因 falling_top 为空会报「数据不足」。

    回退规则：主 token 结果缺榜（rising/falling 任一为空）且连接器配了全局兜底
    token（与主 token 不同）时，用兜底 token 补取全量账户涨跌榜（与 saas_v3 前端
    看到的一致）。仅补缺的一侧，已完整的一侧不动，避免覆盖运营合法的数据范围。
    """
    data, err = _safe_api_get(connector, "/overview/ranking/fluctuation", token=token, timeout=timeout)
    m = data if isinstance(data, dict) else {}
    rising = m.get("rising") or []
    falling = m.get("falling") or []
    fb = getattr(connector, "fallback_token", "") or ""
    if fb and fb != (token or "") and (not rising or not falling):
        data2, _err2 = _safe_api_get(connector, "/overview/ranking/fluctuation", token=fb, timeout=timeout)
        m2 = data2 if isinstance(data2, dict) else {}
        r2 = m2.get("rising") or []
        f2 = m2.get("falling") or []
        if not rising and r2:
            rising = r2
        if not falling and f2:
            falling = f2
        if rising or falling:
            err = None  # 兜底已补齐，原错误（若有）作废
            data = {"rising": rising, "falling": falling}
    return data, err


def fetch_bi_analysis_context(
    connector,
    analysis_type: str,
    token: Optional[str] = None,
    params: Optional[dict] = None,
) -> dict:
    """Tess 数据分析功能的数据加载器。

    analysis_type:
      'daily_summary'          -> 每日/每周大盘绩效复盘
      'scaling_opportunity'    -> 放量与高潜力 Campaign 挖掘
      'finance_check'          -> 月度对账与财务扣量分析
      'account_overview'       -> 账户全景（Campaign/Advertiser 主数据 + 广告主榜）
      'publisher_deepdive'     -> 渠道质量对比（Publisher 目录 + 扣量/质量率）
      'scaling_capacity'       -> 放量容量评估（Campaign Cap + 近 7 日利润/Margin + 全局 Cap）
      'campaign_detail'        -> 单 Campaign 微观下钻（配置/Cap/质量时序/CTIT-ETIT/指标趋势）
      'advertiser_deepdive'    -> 广告主维度（档案 + 日 KPI + 旗下 Campaign + 逐 Campaign 趋势）
      'traffic_policy_check'   -> 流量策略核查（渠道映射/替换渠道/屏蔽规则）
      'kpi_compare'            -> 指标趋势与同期对比（KPI 趋势 + 区间对比）
      'campaign_ranking'       -> 跨 Campaign 排名/诊断（涨跌榜 rising/falling，按 revenue_change 排序，答"哪个 Campaign 环比下滑最快"）

      'pkg_deepdive'           -> 包名维度（/advertiser-publisher-pkg-maps 归因 + /report 聚合，答"com.x 这个包的跑量/转化"）
      'owner_performance'      -> AM/BD 负责人维度（/advertisers?am|bd= 解析名下广告主 + /report 聚合，答"Betty 名下客户消耗"）

    返回结构化的上下文 dict，供 LLM 生成简报。每个子数据源独立容错：
    单个接口失败只会在对应字段标记 error，不会拖垮整个分析。
    """
    params = params or {}
    today = datetime.now()
    yesterday = today - timedelta(days=1)

    # ---------------------------------------------------------------
    # 场景 1：每日/每周绩效复盘
    # ---------------------------------------------------------------
    if analysis_type == "daily_summary":
        daily_kpi, err_kpi = _safe_api_get(
            connector, "/overview/daily-kpi",
            params={"date": yesterday.strftime("%Y-%m-%d")}, token=token,
        )
        ranking, err_rank = _safe_api_get(connector, "/overview/ranking", token=token)
        fluc, err_fluc = _safe_fluctuation_get(connector, token=token)

        # 取最近两日（today / yesterday）做环比
        kpi_list = daily_kpi if isinstance(daily_kpi, list) else []
        latest = kpi_list[-1] if kpi_list else None
        prev = kpi_list[-2] if len(kpi_list) >= 2 else None

        ranking_list = ranking if isinstance(ranking, list) else []
        fluc_map = fluc if isinstance(fluc, dict) else {}

        return {
            "analysis_type": "daily_summary",
            "date": yesterday.strftime("%Y-%m-%d"),
            "today_kpi": latest,
            "yesterday_kpi": prev,
            "overall_kpi_delta": _pct_delta(latest, prev),
            "top_campaigns": ranking_list[:5],
            "rising_gainers": (fluc_map.get("rising") or [])[:3],
            "falling_losers": (fluc_map.get("falling") or [])[:3],
            "errors": [e for e in (err_kpi, err_rank, err_fluc) if e],
        }

    # ---------------------------------------------------------------
    # 场景 2：放量与高潜力 Campaign 挖掘
    # ---------------------------------------------------------------
    elif analysis_type == "scaling_opportunity":
        start_7d = (today - timedelta(days=7)).strftime("%Y-%m-%d")
        end = today.strftime("%Y-%m-%d")
        report, err_report = _safe_api_get(
            connector, "/report",
            params={
                "dimensions": "campaign,publisher",
                "date_start": start_7d,
                "date_end": end,
                "sort_by": "profit",
                "sort_order": "desc",
                "page": 1,
                "page_size": 20,
            },
            token=token,
        )
        quality, err_quality = _safe_api_get(connector, "/campaign-quality/publisher", token=token)

        items = (report or {}).get("items", []) if isinstance(report, dict) else []
        # 筛选 Margin > 25% 且 转化率(CR) > 1.0% 的潜能项
        # 字段注意：/report 维度下转化率字段是 "cr"（不是 cvr），margin 为百分比数值
        opportunities = [
            it for it in items
            if _to_float(it.get("margin")) > 25.0 and _to_float(it.get("cr")) > 1.0
        ]

        return {
            "analysis_type": "scaling_opportunity",
            "time_range": f"{start_7d} ~ {end}",
            "scaling_candidates": opportunities[:5],
            "raw_top_by_profit": items[:5],
            "publisher_quality": (quality or {}).get("items", []) if isinstance(quality, dict) else [],
            "errors": [e for e in (err_report, err_quality) if e],
        }

    # ---------------------------------------------------------------
    # 场景 3：月度对账与财务扣量分析 / 账户级月度营收支出趋势
    # ---------------------------------------------------------------
    elif analysis_type == "finance_check":
        # 调用方契约（前端/文档）：可传 report_month="2026-06"（YYYY-MM，单月），
        # 或显式传 start_date/end_date（YYYYMM，支持自定义区间，如一个季度）。
        # 注意：Teensing /report/month 真实参数名为 start_date/end_date，且接受 YYYYMM（无横杠）格式；
        # 之前误传 report_month=2026-06 会被接口忽略 -> 返回全 0，现已修正。
        # 另：实测 /report/month 不支持 start_date != end_date 的区间（422），
        # 因此 trend_months 需逐月单请求后本地聚合。
        trend_months = params.get("trend_months")
        if params.get("start_date") and params.get("end_date"):
            sd, ed = str(params["start_date"]), str(params["end_date"])
            month_label = f"{sd}~{ed}"
            months_to_fetch = [sd] if sd == ed else []
            if not months_to_fetch:
                # 尝试兼容区间，但已知大概率 422；拆成逐月
                y0, m0 = int(sd[:4]), int(sd[4:6])
                y1, m1 = int(ed[:4]), int(ed[4:6])
                months_to_fetch = []
                y, m = y0, m0
                while (y, m) <= (y1, m1):
                    months_to_fetch.append(f"{y}{m:02d}")
                    m += 1
                    if m > 12:
                        m = 1
                        y += 1
        elif trend_months:
            end_y, end_m = today.year, today.month
            start_ym = end_y * 12 + end_m - (int(trend_months) - 1)
            start_y, start_m = start_ym // 12, start_ym % 12
            if start_m == 0:
                start_y -= 1
                start_m = 12
            months_to_fetch = []
            y, m = start_y, start_m
            for _ in range(int(trend_months)):
                months_to_fetch.append(f"{y}{m:02d}")
                m += 1
                if m > 12:
                    m = 1
                    y += 1
            month_label = f"{start_y}-{start_m:02d} ~ {end_y}-{end_m:02d}"
        else:
            month = params.get("report_month") or today.strftime("%Y-%m")  # "2026-06"
            months_to_fetch = [month.replace("-", "")]  # "202606"
            month_label = month

        all_items: list = []
        monthly_totals: dict = {}
        errors: list = []
        for ym in months_to_fetch:
            res, err = _safe_api_get(
                connector, "/report/month",
                params={"start_date": ym, "end_date": ym, "page_size": 50},
                token=token,
            )
            if err:
                errors.append(err)
            if isinstance(res, dict):
                all_items.extend(res.get("items", []))
                # 按月份聚合（items 里应含 date/month 字段；若无则用请求 ym）
                for it in res.get("items", []):
                    label = str(it.get("date") or it.get("month") or ym)
                    if len(label) == 6 and label.isdigit():
                        label = f"{label[:4]}-{label[4:6]}"
                    bucket = monthly_totals.setdefault(label, {
                        "revenue": 0.0, "calc_revenue": 0.0, "payout": 0.0,
                        "calc_payout": 0.0, "conversions": 0, "items_count": 0,
                    })
                    bucket["revenue"] += _to_float(it.get("revenue"))
                    bucket["calc_revenue"] += _to_float(it.get("calc_revenue"))
                    bucket["payout"] += _to_float(it.get("payout"))
                    bucket["calc_payout"] += _to_float(it.get("calc_payout"))
                    bucket["conversions"] += int(_to_float(it.get("conversions")))
                    bucket["items_count"] += 1

        # 计算营收 (calc_revenue) 与 原始/实结营收 (revenue) 差异较大的记录
        reconcile_diffs = [
            it for it in all_items
            if abs(_to_float(it.get("calc_revenue")) - _to_float(it.get("revenue"))) > 500
        ]

        # 整体汇总：用最近一个月（或唯一月）的 total_data；多个月则自行合计
        total_data = {}
        if months_to_fetch and not total_data:
            # 优先取最后一个月的 total_data
            last_res, _ = _safe_api_get(
                connector, "/report/month",
                params={"start_date": months_to_fetch[-1], "end_date": months_to_fetch[-1], "page_size": 50},
                token=token,
            )
            if isinstance(last_res, dict):
                total_data = last_res.get("total_data", {})

        return {
            "analysis_type": "finance_check",
            "report_month": month_label,
            "total_summary": total_data,
            "monthly_trend": {
                "months": list(monthly_totals.keys()),
                "by_month": {k: {
                    "revenue": round(v["revenue"], 2),
                    "calc_revenue": round(v["calc_revenue"], 2),
                    "payout": round(v["payout"], 2),
                    "calc_payout": round(v["calc_payout"], 2),
                    "profit": round(v["revenue"] - v["payout"], 2),
                    "conversions": v["conversions"],
                    "items_count": v["items_count"],
                } for k, v in monthly_totals.items()},
            },
            "discrepancy_items": reconcile_diffs[:10],
            "sample_items": all_items[:5],
            "errors": errors,
        }

    # ---------------------------------------------------------------
    # 场景 4：账户全景（Campaign / Advertiser 主数据 + 广告主榜）
    # ---------------------------------------------------------------
    elif analysis_type == "account_overview":
        camps, err_c = _safe_api_get(
            connector, "/campaigns", params={"page": 1, "page_size": 100}, token=token,
        )
        advs, err_a = _safe_api_get(
            connector, "/advertisers", params={"page": 1, "page_size": 50}, token=token,
        )
        ranking, err_r = _safe_api_get(connector, "/overview/ranking", token=token)

        camps_list = (camps or {}).get("items", []) if isinstance(camps, dict) else []
        advs_list = (advs or {}).get("items", []) if isinstance(advs, dict) else []
        rank_list = ranking if isinstance(ranking, list) else []

        # 注：campaigns 总量 300 万+，此处仅对首页 100 条最新 Campaign 做抽样统计，
        # 不可当作全局占比；全局规模以 campaign_total / advertiser_total 为准。
        active = [c for c in camps_list if _to_float(c.get("status")) == 1]
        inactive = [c for c in camps_list if _to_float(c.get("status")) != 1]
        missing_cap = [c for c in camps_list if _to_float(c.get("cap")) <= 0]
        top_adv = sorted(rank_list, key=lambda x: _to_float(x.get("revenue")), reverse=True)[:5]

        return {
            "analysis_type": "account_overview",
            "campaign_total": (camps or {}).get("total") if isinstance(camps, dict) else None,
            "advertiser_total": (advs or {}).get("total") if isinstance(advs, dict) else None,
            "sample_size": len(camps_list),
            "sample_active_count": len(active),
            "sample_inactive_count": len(inactive),
            "sample_missing_cap_count": len(missing_cap),
            "sample_active_campaigns": _pick_many(
                active[:12], ["id", "name", "advertiser_id", "country", "cap", "weget", "status"]
            ),
            "sample_campaigns_missing_cap": _pick_many(
                missing_cap[:10], ["id", "name", "advertiser_id", "status"]
            ),
            "top_advertisers_by_revenue": _pick_many(
                top_adv, ["advertiser_id", "advertiser_name", "revenue", "profit", "margin", "revenue_change"]
            ),
            "errors": [e for e in (err_c, err_a, err_r) if e],
        }

    # ---------------------------------------------------------------
    # 场景 5：渠道质量对比（Publisher 目录 + 扣量/质量率）
    # ---------------------------------------------------------------
    elif analysis_type == "publisher_deepdive":
        # /publishers 分页拉全量（线上 API 单页上限 100，publisher 总数 663）。若只取首页，
        # pub_map 仅含前 100 个 → 其余 publisher 的 status/margin 落为 None，与 MySQL 直连
        # （一次回全量）结果不一致。分页拉全保证两侧一致且无静默缺字段。
        pubs_list = []
        err_p = None
        pub_total = None
        for pg in range(1, 30):
            p, e = _safe_api_get(
                connector, "/publishers",
                params={"page": pg, "page_size": 100}, token=token,
            )
            if e:
                err_p = e
                break
            if not isinstance(p, dict):
                break
            items = p.get("items", [])
            if pub_total is None:
                pub_total = p.get("total")
            pubs_list.extend(items)
            if len(items) < 100:
                break
        quality, err_q = _safe_api_get(connector, "/campaign-quality/publisher", token=token)

        q_items = (quality or {}).get("items", []) if isinstance(quality, dict) else []
        pub_map = {_to_float(p.get("id")): p for p in pubs_list}

        enriched = []
        for it in q_items:
            pid = _to_float(it.get("publisher_id"))
            t = it.get("total") or {}
            conv = _to_float(t.get("conversions"))
            pb = _to_float(t.get("postback_conversions"))
            pub = pub_map.get(pid, {})
            enriched.append({
                "publisher_id": pid,
                "publisher_name": it.get("publisher_name"),
                "publisher_margin": _to_float(pub.get("margin")),
                "publisher_status": pub.get("status"),
                "total_clicks": _to_float(t.get("clicks")),
                "total_conversions": conv,
                "postback_conversions": pb,
                "postback_gap": round(conv - pb, 2),
                "q1_rate": _to_float(t.get("q1_rate")),
                "q2_rate": _to_float(t.get("q2_rate")),
                "reject_rate": _to_float(t.get("reject_rate")),
            })
        enriched.sort(key=lambda x: x["total_clicks"], reverse=True)

        # 标记疑似质量问题：有 reject / q1 / q2 扣量，或回传缺口 > 10%
        flagged = [
            e for e in enriched
            if e["reject_rate"] > 0 or e["q1_rate"] > 0 or e["q2_rate"] > 0
            or (e["total_conversions"] > 0 and e["postback_gap"] > 0.1 * e["total_conversions"])
        ]

        # 若调用方同时指定 publisher_id 与 campaign_ids，额外拉取该渠道的细分质量
        # （/campaign-quality/publisher/channels 实测需要 campaign_ids，否则 422；publisher 维度下钻无 campaign 上下文，跳过）
        channel_quality, err_ch = (None, None)
        if params.get("publisher_id") and params.get("campaign_ids"):
            channel_quality, err_ch = _safe_api_get(
                connector, "/campaign-quality/publisher/channels",
                params={"publisher_id": str(params["publisher_id"]),
                        "campaign_ids": params["campaign_ids"]}, token=token,
            )

        return {
            "analysis_type": "publisher_deepdive",
            "publisher_total": pub_total,
            "quality_publisher_count": len(q_items),
            "top_publishers_by_clicks": enriched[:8],
            "flagged_quality_issues": flagged[:10],
            "channel_quality": (channel_quality or {}).get("items", []) if isinstance(channel_quality, dict) else [],
            "errors": [e for e in (err_p, err_q, err_ch) if e],
        }

    # ---------------------------------------------------------------
    # 场景 6：放量容量评估（Campaign Cap + 近 7 日利润/Margin）
    # ---------------------------------------------------------------
    elif analysis_type == "scaling_capacity":
        start_7d = (today - timedelta(days=7)).strftime("%Y-%m-%d")
        end = today.strftime("%Y-%m-%d")
        report, err_r = _safe_api_get(
            connector, "/report",
            params={
                "dimensions": "campaign,publisher",
                "date_start": start_7d,
                "date_end": end,
                "sort_by": "profit",
                "sort_order": "desc",
                "page": 1,
                "page_size": 30,
            },
            token=token,
        )

        r_items = (report or {}).get("items", []) if isinstance(report, dict) else []

        # 按 campaign 聚合近 7 日表现（跨 publisher 求和）
        agg = defaultdict(lambda: {"name": "", "profit": 0.0, "revenue": 0.0, "payout": 0.0,
                                   "clicks": 0, "conversions": 0, "margin_sum": 0.0, "n": 0})
        for it in r_items:
            cid = _to_float(it.get("campaign_id"))
            a = agg[cid]
            a["name"] = a["name"] or it.get("campaign_name") or ""
            a["profit"] += _to_float(it.get("profit"))
            a["revenue"] += _to_float(it.get("revenue"))
            a["payout"] += _to_float(it.get("payout"))
            a["clicks"] += int(_to_float(it.get("clicks")))
            a["conversions"] += int(_to_float(it.get("conversions")))
            a["margin_sum"] += _to_float(it.get("margin"))
            a["n"] += 1

        # 用 report 命中的 campaign_id 精确回查 /campaigns 的 Cap 配置（避免 3M 全量）
        camp_map = {}
        cids = [str(int(c)) for c in agg.keys() if c]
        err_c = None
        for i in range(0, len(cids), 100):
            chunk = cids[i:i + 100]
            camps, e = _safe_api_get(
                connector, "/campaigns",
                params={"campaign_ids": ",".join(chunk), "page": 1, "page_size": 100},
                token=token,
            )
            if e:
                err_c = e
                continue
            for c in ((camps or {}).get("items", []) if isinstance(camps, dict) else []):
                camp_map[_to_float(c.get("id"))] = c

        candidates = []
        for cid, a in agg.items():
            camp = camp_map.get(cid, {})
            margin_avg = round(a["margin_sum"] / a["n"], 2) if a["n"] else 0.0
            candidates.append({
                "campaign_id": cid,
                "campaign_name": a["name"] or camp.get("name") or "unknown",
                "profit_7d": round(a["profit"], 2),
                "revenue_7d": round(a["revenue"], 2),
                "margin_avg": margin_avg,
                "clicks_7d": a["clicks"],
                "conversions_7d": a["conversions"],
                "cap": _to_float(camp.get("cap")),
                "click_cap": _to_float(camp.get("click_cap")),
                "monthly_cap": _to_float(camp.get("monthly_cap")),
            })
        candidates.sort(key=lambda x: x["profit_7d"], reverse=True)

        # 放量空间：盈利且高 Margin 但 Cap 偏低（0 < cap <= 500）
        scaling_room = [
            c for c in candidates
            if c["profit_7d"] > 0 and c["margin_avg"] > 25 and 0 < c["cap"] <= 500
        ][:8]
        # 容量浪费：近 7 日亏损却仍挂着 Cap
        over_cap_waste = [c for c in candidates if c["profit_7d"] <= 0 and c["cap"] > 0][:8]

        # 叠加全局 Cap 设置（/global-settings），用于判断账户级容量天花板
        gsettings, err_g = _safe_api_get(connector, "/global-settings", token=token)

        return {
            "analysis_type": "scaling_capacity",
            "time_range": f"{start_7d} ~ {end}",
            "global_cap": (gsettings or {}).get("global_cap") if isinstance(gsettings, dict) else None,
            "campaigns_with_performance": len(candidates),
            "scaling_room": scaling_room,
            "over_cap_waste": over_cap_waste,
            "top_by_profit": candidates[:8],
            "errors": [e for e in (err_r, err_c, err_g) if e],
        }

    # ---------------------------------------------------------------
    # 场景 7：单 Campaign 微观下钻（配置 / 质量 / CTIT-ETIT / 指标趋势）
    # ---------------------------------------------------------------
    elif analysis_type == "campaign_detail":
        cid = params.get("campaign_id")
        if not cid:
            return {
                "analysis_type": "campaign_detail",
                "errors": ["campaign_detail 需要 campaign_id 参数（问题里含 '<id>camp' 或 'ctit/etit'，或显式传 campaign_id）"],
            }
        cid = str(cid)
        cfg, err_cfg = _safe_api_get(
            connector, "/campaigns", params={"campaign_ids": cid, "page": 1, "page_size": 10}, token=token,
        )
        detail, err_det = _safe_api_get(connector, "/campaign-detail", params={"campaign_ids": cid}, token=token)
        quality, err_q = _safe_api_get(connector, "/campaign-quality", params={"campaign_ids": cid}, token=token)
        trend, err_t = _safe_api_get(connector, "/campaign-kpi-trend", params={"campaign_ids": cid}, token=token)
        ctit, err_c = _safe_api_get(connector, "/campaign-ctit-etit", params={"campaign_id": cid}, token=token)

        cfg_items = (cfg or {}).get("items", []) if isinstance(cfg, dict) else []
        det = detail if isinstance(detail, dict) else {}
        q_items = (quality or {}).get("items", []) if isinstance(quality, dict) else []
        t_items = (trend or {}).get("items", []) if isinstance(trend, dict) else []
        ctit_data = ctit if isinstance(ctit, dict) else {}

        return {
            "analysis_type": "campaign_detail",
            "campaign_id": cid,
            "campaign_config": _pick_many(cfg_items[:1],
                ["id", "name", "advertiser_id", "publisher_id", "country", "cap", "click_cap", "status", "kpi"]) if cfg_items else [],
            "detail": {k: det.get(k) for k in ("t_campaign_id", "campaigns", "events", "advertisers")},
            "quality_timeseries": _pick_many(q_items,
                ["time_label", "conversions", "postback_conversions", "q1_rate", "q2_rate", "reject_rate"])[:7],
            "kpi_trend": _pick_many(t_items,
                ["time_label", "revenue", "clicks", "cvr", "margin_rate", "payout"])[:7],
            "ctit_etit": {k: ctit_data.get(k) for k in ("ctit", "etit")},
            "errors": [e for e in (err_cfg, err_det, err_q, err_t, err_c) if e],
        }

    # ---------------------------------------------------------------
    # 场景 8：广告主维度（档案 + 日 KPI + 旗下 Campaign + 逐 Campaign 趋势）
    # ---------------------------------------------------------------
    elif analysis_type == "advertiser_deepdive":
        aid = params.get("advertiser_id")
        if not aid:
            return {"analysis_type": "advertiser_deepdive",
                    "errors": ["advertiser_deepdive 需要 advertiser_id 参数"]}
        aid = str(aid)
        # 时间范围：优先用户明示（7/8/9/10月等），否则默认最近 30 天
        ds = params.get("date_start") or (today - timedelta(days=30)).strftime("%Y-%m-%d")
        de = params.get("date_end") or today.strftime("%Y-%m-%d")
        long_span = (datetime.strptime(de, "%Y-%m-%d") - datetime.strptime(ds, "%Y-%m-%d")).days > 35
        rec, err_r = _safe_api_get(connector, f"/advertisers/{aid}", token=token)
        # 拿旗下 Campaign 列表：列表只关心『有哪些 campaign』，与历史区间无关。
        # 长周期（如 7-10 月）绝不用整段区间拉 campaign-daily-kpi —— 大广告主整段慢查询会吃光
        # 80s 取数预算；直接用短区间（最近 30 天）拉，数据量小必快；整段仅作短区间失败时的极端兜底。
        # 两路都设 25s 短超时：单请求最多 25s 快速失败，绝不会把 80s 预算拖死。
        # 快照来源：优先全区间（ds~de）拿 campaign-daily-kpi，覆盖 7-10 月全部头部
        # campaign 的 campaign_status_name（修复长周期下『近期无活动的头部 campaign』status 全 null）；
        # 全区间对大广告主可能偏慢，故 25s 超时后回退短区间（最近 30 天），保证不拖死 80s 预算。
        daily, err_d = _safe_api_get(
            connector, "/advertisers/campaign-daily-kpi",
            params={"advertiser_id": aid, "date_start": ds, "date_end": de}, token=token,
            timeout=25,
        )
        if err_d:  # 全区间超时 -> 回退短区间（最近 30 天），status 可能不全但不拖死预算
            daily, err_d = _safe_api_get(
                connector, "/advertisers/campaign-daily-kpi",
                params={"advertiser_id": aid, "date_start": (today - timedelta(days=30)).strftime("%Y-%m-%d"),
                        "date_end": de}, token=token, timeout=25,
            )
        rec_d = rec if isinstance(rec, dict) else {}
        daily_d = daily if isinstance(daily, dict) else {}
        campaigns = daily_d.get("campaigns") or []
        # 旗下 Campaign 趋势（真正回答『月度变化』的数据）：
        # 关键坑——上游 /campaign-kpi-trend 对超长区间（如 7-10 月）只回最近 ~7 天，
        # 导致 7/8/9 月全空。因此长周期必须『逐 Campaign × 逐月』拉（单月 ≤31 天不会触发截断），
        # 本地再用 _monthly_from_daily 把跨月日序列聚合成每月一个代表点。
        # 短周期（≤35 天）单 campaign 整段拉即可（区间短不触发截断），保留近 10 天日明细。
        # 头部 Campaign 优先（按近期营收排序），控制请求数在 80s 预算内。
        campaign_trends = {}
        trend_errs = []

        def _fetch_full(cid):
            try:
                t, err = _safe_api_get(connector, "/campaign-kpi-trend",
                                       params={"campaign_ids": cid, "date_start": ds, "date_end": de},
                                       token=token, timeout=25)
                items = (t or {}).get("items", []) if isinstance(t, dict) else []
                series = _pick_many(items,
                    ["time_label", "revenue", "clicks", "cvr", "margin_rate", "payout"])[:10]
                return cid, series, err
            except Exception as e:  # noqa: BLE001 —— 单 campaign 趋势失败不应拖垮整轮
                return cid, [], f"trend fetch failed: {type(e).__name__}: {e}"

        def _fetch_month(cid, y, m):
            ms, me = _month_window(y, m, de)
            try:
                t, err = _safe_api_get(connector, "/campaign-kpi-trend",
                                       params={"campaign_ids": cid, "date_start": ms, "date_end": me},
                                       token=token, timeout=20)
                items = (t or {}).get("items", []) if isinstance(t, dict) else []
                return cid, items, err
            except Exception as e:  # noqa: BLE001
                return cid, [], f"trend fetch failed: {type(e).__name__}: {e}"

        campaign_summary = []
        camp_master = {}
        if long_span:
            # 长周期：优先用 /report 批量聚合（一次覆盖 30 个 campaign 全区间），
            # 若上游 /report 无数据或失败，回退到旧的逐 campaign 逐月拉取，保证兼容性。
            def _fetch_summary_page(page):
                return _safe_api_get(
                    connector, "/report",
                    params={
                        "advertiser_ids": aid,
                        "dimensions": "campaign",
                        "date_start": ds,
                        "date_end": de,
                        "page": page,
                        "page_size": 100,
                    },
                    token=token, timeout=45,
                )

            summary_items = []
            err_summary = None
            with ThreadPoolExecutor(max_workers=2) as ex:
                futs = {ex.submit(_fetch_summary_page, p): p for p in (1, 2)}
                for fut in as_completed(futs):
                    r, err = fut.result()
                    if err:
                        err_summary = err
                    if isinstance(r, dict) and r.get("items"):
                        summary_items.extend(r["items"])
            if err_summary:
                trend_errs.append(err_summary)

            if summary_items:
                # 新路径：/report 批量聚合
                ADV_CAMP_MAX = 30
                ranked = sorted(
                    summary_items,
                    key=lambda c: _to_float(c.get("revenue")) or 0,
                    reverse=True,
                )
                top_items = ranked[:ADV_CAMP_MAX]
                campaign_summary = top_items
                # 去重：上游分页偶发重复行时，避免同一 campaign 被请求两次
                top_ids, _seen = [], set()
                for c in top_items:
                    cid = c.get("campaign_id")
                    if cid and str(cid) not in _seen:
                        _seen.add(str(cid))
                        top_ids.append(str(cid))
                jobs = top_ids  # 供下方『无数据』判断复用

                # 步骤2：批量取 top campaign 的日明细，本地按月聚合（替代 campaign-kpi-trend 逐月）。
                if top_ids:
                    def _fetch_detail_page(page):
                        return _safe_api_get(
                            connector, "/report",
                            params={
                                "campaign_ids": ",".join(top_ids),
                                "dimensions": "campaign,date",
                                "date_start": ds,
                                "date_end": de,
                                "page": page,
                                "page_size": 100,
                            },
                            token=token, timeout=60,
                        )

                    MAX_DETAIL_PAGES = 30  # 30 camp × 100 天 ≈ 30 页，覆盖常见情况
                    detail_items = []
                    err_detail = None
                    started = time.monotonic()
                    with ThreadPoolExecutor(max_workers=min(MAX_DETAIL_PAGES, 8)) as ex:
                        futs = {ex.submit(_fetch_detail_page, p): p for p in range(1, MAX_DETAIL_PAGES + 1)}
                        for fut in as_completed(futs):
                            if time.monotonic() - started > 70:  # 全局兜底：不拖死 80s 预算
                                trend_errs.append("取数接近整体预算上限，剩余明细未拉取")
                                break
                            r, err = fut.result()
                            if err:
                                err_detail = err
                            if isinstance(r, dict) and r.get("items"):
                                detail_items.extend(r["items"])
                    if err_detail:
                        trend_errs.append(err_detail)

                    raw_trends = defaultdict(list)
                    for it in detail_items:
                        cid = str(it.get("campaign_id"))
                        if not cid:
                            continue
                        raw_trends[cid].append({
                            "time_label": it.get("date"),
                            "revenue": it.get("revenue"),
                            "clicks": it.get("clicks"),
                            "conversions": it.get("conversions"),
                            "cvr": it.get("cr"),
                            "margin_rate": it.get("margin"),
                            "payout": it.get("payout"),
                        })
                    for cid, items in raw_trends.items():
                        campaign_trends[cid] = _monthly_from_daily(items)

                    # 步骤3：为快照未覆盖的 top campaign 补状态。
                    # campaign-daily-kpi 走 advertiser_id 只回『近期活跃』campaign（且忽略
                    # campaign_ids 过滤），故停投但有营收的头部 campaign 不在其中 -> status 会 null。
                    # 改用 /campaigns?campaign_ids= 按 id 精确回目录（不受活跃度限制），其 status
                    # 为数字且 status_name 恒空，故用 _camp_status_label 把数字映射成 Active/Stop…。
                    snap_ids = {str(c.get("campaign_id")) for c in campaigns if c.get("campaign_id")}
                    miss_ids = [cid for cid in top_ids if cid not in snap_ids]
                    if miss_ids:
                        sb, err_sb = _safe_api_get(
                            connector, "/campaigns",
                            params={"campaign_ids": ",".join(miss_ids), "page": 1, "page_size": 100},
                            token=token, timeout=30,
                        )
                        if err_sb:
                            trend_errs.append(err_sb)
                        else:
                            sb_d = sb if isinstance(sb, dict) else {}
                            for c in (sb_d.get("items") or []):
                                cid = c.get("campaign_id") or c.get("id")
                                if not cid:
                                    continue
                                cid_s = str(cid)
                                if cid_s not in miss_ids or cid_s in camp_master:
                                    continue
                                camp_master[cid_s] = {
                                    "campaign_id": cid,
                                    "campaign_status_name": _camp_status_label(c.get("status")),
                                    "campaign_name": c.get("campaign_name") or c.get("name"),
                                }
            else:
                # 回退路径：/report 不可用（测试 Mock 或上游失败）时走旧逻辑
                months = _months_between(ds, de)
                ranked = sorted(
                    campaigns,
                    key=lambda c: _to_float(c.get("revenue") or (c.get("total") or {}).get("revenue")) or 0,
                    reverse=True,
                )
                ADV_CAMP_MAX = 8  # 头部优先，控制请求数
                ranked_ids = [str(c.get("campaign_id")) for c in ranked if c.get("campaign_id")][:ADV_CAMP_MAX]
                jobs = [(cid, y, m) for cid in ranked_ids for (y, m) in months]
                JOB_CAP = 40
                if len(jobs) > JOB_CAP:
                    jobs = jobs[:JOB_CAP]
                    trend_errs.append(f"Campaign×月份组合数超 {JOB_CAP}，已截断到前 {JOB_CAP} 个任务（优先头部 Campaign + 近期月份）")
                if jobs:
                    started = time.monotonic()
                    with ThreadPoolExecutor(max_workers=min(len(jobs), 12)) as ex:
                        futs = {ex.submit(_fetch_month, cid, y, m): (cid, y, m) for (cid, y, m) in jobs}
                        for fut in as_completed(futs):
                            if time.monotonic() - started > 72:  # 全局兜底：绝不拖死 80s 预算
                                trend_errs.append("取数接近整体预算上限，剩余 Campaign 月份趋势未拉取")
                                break
                            cid, items, err = fut.result()
                            if err:
                                trend_errs.append(err)
                            if items:
                                campaign_trends.setdefault(cid, []).extend(items)
                    # 逐 campaign 把跨月日序列聚合成每月一个代表点
                    for cid, items in list(campaign_trends.items()):
                        campaign_trends[cid] = _monthly_from_daily(items)
        else:
            # 短周期：用 /advertisers/campaign-daily-kpi 返回的 campaigns 直接取趋势
            # 注：该接口的 campaign 结构里 revenue 在 total.revenue，不要误用顶层 revenue
            ranked = sorted(campaigns, key=lambda c: _to_float((c.get("total") or {}).get("revenue")) or 0, reverse=True)
            ADV_CAMP_MAX = 15
            trend_ids = [str(c.get("campaign_id")) for c in ranked if c.get("campaign_id")][:ADV_CAMP_MAX]
            if trend_ids:
                with ThreadPoolExecutor(max_workers=min(len(trend_ids), 8)) as ex:
                    futs = {ex.submit(_fetch_full, cid): cid for cid in trend_ids}
                    for fut in as_completed(futs):
                        cid, series, err = fut.result()
                        if series:
                            campaign_trends[cid] = series
                        if err:
                            trend_errs.append(err)
            jobs = trend_ids  # 供下方『无数据』判断复用

        if not campaign_trends and jobs:
            trend_errs.append("逐 Campaign 趋势取数失败，无可用趋势")
        return {
            "analysis_type": "advertiser_deepdive",
            "advertiser_id": aid,
            "date_range": f"{ds} ~ {de}",
            "long_span": long_span,
            "profile": {k: rec_d.get(k) for k in ("id", "name", "user_name", "bd", "am", "status", "status_name", "jointime")},
            "daily_kpi": {
                "advertiser_id": daily_d.get("advertiser_id"),
                "start_date": ds,
                "end_date": de,
                "total": daily_d.get("total"),
                "campaigns": campaigns,
            },
            "campaign_trends": campaign_trends,
            "campaign_summary": campaign_summary,
            "campaign_master": camp_master,
            "errors": [e for e in (err_r, err_d, *trend_errs) if e],
        }

    # ---------------------------------------------------------------
    # 场景 9：流量策略核查（渠道映射 / 替换渠道 / 屏蔽规则）
    # ---------------------------------------------------------------
    elif analysis_type == "traffic_policy_check":
        pid = params.get("publisher_id")
        cid = params.get("campaign_id")
        if not pid and not cid:
            return {"analysis_type": "traffic_policy_check",
                    "errors": ["traffic_policy_check 需要 publisher_id 或 campaign_id 参数"]}
        # 若只给了 campaign_id，先解析其 publisher_id 以拉取映射/替换规则
        if not pid and cid:
            c0, _ = _safe_api_get(connector, "/campaigns",
                                  params={"campaign_ids": str(cid), "page": 1, "page_size": 1}, token=token)
            c0_items = (c0 or {}).get("items", []) if isinstance(c0, dict) else []
            pid = _to_float((c0_items[0] or {}).get("publisher_id")) if c0_items else None
        pid_s = str(int(pid)) if pid else None
        mapping, err_m = _safe_api_get(
            connector, "/mapping-publisher-channels",
            params={"publisher_id": pid_s} if pid_s else {}, token=token)
        replace, err_rp = _safe_api_get(
            connector, "/replace-channels",
            params={"publisher_id": pid_s} if pid_s else {}, token=token)
        block_params = {"campaign_id": str(cid)} if cid else ({"publisher_id": pid_s} if pid_s else {})
        blocks, err_b = _safe_api_get(connector, "/publisher-campaign-blocks", params=block_params, token=token)
        return {
            "analysis_type": "traffic_policy_check",
            "publisher_id": pid,
            "campaign_id": cid,
            "mapping_publisher_channels": (mapping or {}).get("items", []) if isinstance(mapping, dict) else [],
            "replace_channels": (replace or {}).get("items", []) if isinstance(replace, dict) else [],
            "blocks": (blocks or {}).get("items", []) if isinstance(blocks, dict) else [],
            "errors": [e for e in (err_m, err_rp, err_b) if e],
        }

    # ---------------------------------------------------------------
    # 场景 10：指标趋势与同期对比
    # ---------------------------------------------------------------
    elif analysis_type == "kpi_compare":
        cid = params.get("campaign_id")
        if not cid:
            return {"analysis_type": "kpi_compare",
                    "errors": ["kpi_compare 需要 campaign_id 参数（趋势/对比对象）"]}
        cid = str(cid)
        ds = params.get("date_start") or (today - timedelta(days=7)).strftime("%Y-%m-%d")
        de = params.get("date_end") or today.strftime("%Y-%m-%d")
        trend, err_t = _safe_api_get(connector, "/campaign-kpi-trend", params={"campaign_ids": cid}, token=token)
        compare, err_c = _safe_api_get(
            connector, "/campaign-compare",
            params={"campaign_ids": cid, "date_start": ds, "date_end": de}, token=token,
        )
        t_items = (trend or {}).get("items", []) if isinstance(trend, dict) else []
        cmp_d = compare if isinstance(compare, dict) else {}
        return {
            "analysis_type": "kpi_compare",
            "campaign_id": cid,
            "date_range": f"{ds} ~ {de}",
            "kpi_trend": _pick_many(t_items,
                ["time_label", "revenue", "clicks", "cvr", "margin_rate", "payout"])[:7],
            "period_compare": {k: cmp_d.get(k) for k in
                ("current_period", "previous_period", "revenue", "profit", "conversions", "cvr")},
            "errors": [e for e in (err_t, err_c) if e],
        }

    # ---------------------------------------------------------------
    # 场景 9：跨 Campaign 排名 / 诊断（"哪个 Campaign 利润环比下滑最快"）
    # ---------------------------------------------------------------
    elif analysis_type == "campaign_ranking":
        # —— 日级意图（今日/今天/昨天/当日/日环比）→ 走 report_hour_new 日环比，而非 fluctuation 月度环比 ——
        _q = (params.get("question") or "").lower()
        _daily_kw = ("今日", "今天", "当日", "当天", "日环比", "日跌幅", "日下滑", "日涨跌", "今日", "昨天", "昨日")
        _is_daily = any(k in _q for k in _daily_kw)
        if _is_daily:
            _anchor = today.strftime("%Y-%m-%d")
            if ("昨日" in _q) or ("昨天" in _q):
                _anchor = (today - timedelta(days=1)).strftime("%Y-%m-%d")
            _daily_ctx = (connector._report_daily_campaign_change(_anchor)
                          if hasattr(connector, "_report_daily_campaign_change")
                          else {"items": []})
            _ditems = _daily_ctx.get("items") or []
            _d_curr = _daily_ctx.get("date_curr")
            _d_prev = _daily_ctx.get("date_prev")

            def _mk_daily(it):
                return {
                    "campaign_id": _fmt_id(it.get("campaign_id")),
                    "campaign_name": it.get("campaign_name", ""),
                    "revenue_change": it.get("revenue_change"),
                    "profit_change": it.get("profit_change"),
                    "revenue_change_pct": it.get("revenue_change_pct"),
                    "profit_change_pct": it.get("profit_change_pct"),
                    "revenue": it.get("revenue"),
                    "profit": it.get("profit"),
                    "margin": it.get("margin"),
                }

            _enriched = [_mk_daily(x) for x in _ditems]
            _falling = sorted(_enriched, key=_change_metric)[:10]
            _rising = sorted(_enriched, key=lambda x: -_change_metric(x))[:10]
            _intraday = (_d_curr == today.strftime("%Y-%m-%d"))
            _note = (
                f"日环比涨跌榜由 report_hour_new 按 (date,campaign) 聚合得出，对比 {_d_prev} → {_d_curr} "
                f"逐 Campaign 利润/营收日环比；排序优先利润环比(profit_change_pct)，缺失时退营收环比。"
            )
            if _intraday:
                _note += f" 注意：{_d_curr} 为当日且数据仍在回写，今日为盘中值，日环比仅供盘中参考。"
            _errs = []
            if not _ditems:
                _errs.append("report_hour_new 近两日均无 campaign 日级数据（可能数据延迟）")
            return {
                "analysis_type": "campaign_ranking",
                "daily": True,
                "date_curr": _d_curr,
                "date_prev": _d_prev,
                "metric_note": _note + " falling_top 已按环比变化升序排列，[0] 即下滑最快的 Campaign。",
                "rising_top": _rising,
                "falling_top": _falling,
                "errors": _errs,
            }
        # fluctuation 是平台唯一的「全量 campaign 涨跌榜」免过滤来源；
        # /report 不带 campaign_ids 等过滤时返回空，无法单独算全量榜。
        # 因此：先用 fluctuation 拿全量榜（id + rising 完整信息），再用 /report?campaign_ids
        # 回补真实 revenue/profit 算 profit_change 并补全 campaign_name（取昨日 vs 前日两完整日）。
        fluc, err_fluc = _safe_fluctuation_get(connector, token=token, timeout=30)
        fluc_map = fluc if isinstance(fluc, dict) else {}
        rising_raw = fluc_map.get("rising") or []
        falling_raw = fluc_map.get("falling") or []
        ids = sorted({_fmt_id(x.get("campaign_id")) for x in (rising_raw + falling_raw) if x.get("campaign_id")})
        profit_map = {}
        if ids:
            yesterday = (today - timedelta(days=1)).strftime("%Y-%m-%d")
            day_before = (today - timedelta(days=2)).strftime("%Y-%m-%d")
            report, err_r = _safe_api_get(
                connector, "/report",
                params={
                    "dimensions": "date,hour,campaign",
                    "campaign_ids": ",".join(ids),
                    "date_start": day_before,
                    "date_end": yesterday,
                    "page": 1,
                    "page_size": 100,
                },
                token=token, timeout=30,
            )
            if report:
                profit_map = {c["campaign_id"]: c for c in _build_campaign_change(report, day_before, yesterday)}

        def _enrich(item):
            cid = _fmt_id(item.get("campaign_id"))
            p = profit_map.get(cid, {})
            # 利润环比优先用 /report 按日回补的真实值；回补不到时直接用 fluctuation 月度榜同口径的 profit_change。
            # revenue/profit 绝对值同理，避免停投 campaign 在 report_hour_new 无近两日数据导致全空。
            profit_change = p.get("profit_change")
            if profit_change is None:
                profit_change = item.get("profit_change")
            revenue = p.get("revenue")
            if revenue is None:
                revenue = item.get("revenue")
            profit = p.get("profit")
            if profit is None:
                profit = item.get("profit")
            return {
                "campaign_id": cid,
                "campaign_name": p.get("campaign_name") or item.get("campaign_name", ""),
                "revenue_change": item.get("revenue_change", p.get("revenue_change")),
                "profit_change": profit_change,
                "revenue": revenue,
                "profit": profit,
            }

        rising = [_enrich(x) for x in rising_raw]
        falling = [_enrich(x) for x in falling_raw]
        metric_note = (
            "涨跌榜由 /overview/ranking/fluctuation 提供全量 campaign 环比（营收 revenue_change 由平台计算）；"
            "利润(profit_change)与 campaign_name 由 /report?campaign_ids 回补（取昨日 vs 前日两完整日）。"
            "排序优先利润环比，缺失时退到营收环比。"
        )
        falling_sorted = sorted(falling, key=_change_metric)[:10]
        rising_sorted = sorted(rising, key=lambda x: -_change_metric(x))[:10]
        errs = []
        if err_fluc:
            errs.append(err_fluc)
        if not (rising or falling):
            errs.append("fluctuation 当前返回空（上游涨跌榜无数据，可能数据延迟）")
        return {
            "analysis_type": "campaign_ranking",
            "metric_note": metric_note + " falling_top 已按环比变化升序排列，[0] 即下滑最快的 Campaign。",
            "rising_top": rising_sorted,
            "falling_top": falling_sorted,
            "errors": errs,
        }

    # ---------------------------------------------------------------
    # 场景 12：包名维度（跨 Campaign 消耗 / PKG 映射 / 转化率）
    # ---------------------------------------------------------------
    elif analysis_type == "pkg_deepdive":
        pkg = params.get("package_name")
        if not pkg:
            return {"analysis_type": "pkg_deepdive",
                    "errors": ["pkg_deepdive 需要 package_name（包名，如 com.xxx.yyy 或 pkg:xxx）"]}
        pkg = str(pkg)
        maps, err_m = _safe_api_get(
            connector, "/advertiser-publisher-pkg-maps",
            params={"packagename": pkg, "page": 1, "page_size": 100}, token=token)
        m_items = (maps or {}).get("items", []) if isinstance(maps, dict) else []
        adv_ids = sorted({_fmt_id(i.get("advertiser_id")) for i in m_items if i.get("advertiser_id")})
        pub_ids = sorted({_fmt_id(i.get("publisher_id")) for i in m_items if i.get("publisher_id")})

        start_7d = (today - timedelta(days=7)).strftime("%Y-%m-%d")
        end = today.strftime("%Y-%m-%d")
        if adv_ids or pub_ids:
            r_params = {"dimensions": "campaign,publisher", "date_start": start_7d, "date_end": end,
                        "page": 1, "page_size": 100}
            # 主过滤用广告主（pkg-maps 归因出的归属广告主）；仅当无广告主时才退化按渠道过滤（兜底，较粗）
            if adv_ids:
                r_params["advertiser_ids"] = ",".join(adv_ids)
            elif pub_ids:
                r_params["publisher_ids"] = ",".join(pub_ids)
            report, err_r = _safe_api_get(connector, "/report", params=r_params, token=token)
            r_items = (report or {}).get("items", []) if isinstance(report, dict) else []
            # 注：/report 行 package_name 多为空，且映射渠道与实际投放渠道未必一致，
            # 故不再按 package_name 二次过滤（否则整体归零）；归因透明度由下方 publisher_ids 字段保留。
        else:
            report, err_r = (None, None)
            r_items = []
        agg = _aggregate_report(r_items)
        return {
            "analysis_type": "pkg_deepdive",
            "package_name": pkg,
            "pkg_maps_count": len(m_items),
            "advertiser_ids": adv_ids,
            "publisher_ids": pub_ids,
            "time_range": f"{start_7d} ~ {end}",
            "metric_note": "包名系统级表现由 /advertiser-publisher-pkg-maps 解析出归属的广告主/渠道，再用 /report 聚合近 7 日营收/利润/Margin；若 pkg-maps 无该包登记，则无法归因系统级消耗（接口未提供 /report?package_name 过滤）。",
            "report_summary": agg,
            "report_rows": _pick_many(r_items,
                ["date", "campaign_id", "campaign_name", "publisher_id", "publisher_name",
                 "revenue", "profit", "payout", "clicks", "conversions", "cvr", "margin_rate"], 15),
            "errors": [e for e in (err_m, err_r) if e],
        }

    # ---------------------------------------------------------------
    # 场景 13：AM/BD 负责人维度（名下广告主实时消耗与对账）
    # ---------------------------------------------------------------
    elif analysis_type == "owner_performance":
        uid = params.get("owner_user_id")
        if not uid:
            return {"analysis_type": "owner_performance",
                    "errors": ["owner_performance 需要 owner_user_id（由负责人姓名经 /users/options 解析，或显式透传）"]}
        role = params.get("owner_role") or None
        # 未指定角色则 am/bd 双查取并集
        adv_ids = set()
        for r in (["am", "bd"] if role is None else [role]):
            # 分页扫描（API 限制 page_size<=100，单角色最多取 5 页 = 500 个广告主）
            for pg in range(1, 6):
                advs, _ = _safe_api_get(connector, "/advertisers",
                                        params={r: str(uid), "page": pg, "page_size": 100}, token=token)
                items = (advs or {}).get("items", []) if isinstance(advs, dict) else []
                if not items:
                    break
                for it in items:
                    adv_ids.add(_fmt_id(it.get("id")))
                if len(items) < 100:
                    break
        adv_ids = sorted(adv_ids)
        start_7d = (today - timedelta(days=7)).strftime("%Y-%m-%d")
        end = today.strftime("%Y-%m-%d")
        if adv_ids:
            report, err_r = _safe_api_get(
                connector, "/report",
                params={"dimensions": "advertiser", "date_start": start_7d, "date_end": end,
                        "advertiser_ids": ",".join(adv_ids), "page": 1, "page_size": 100}, token=token)
            r_items = (report or {}).get("items", []) if isinstance(report, dict) else []
        else:
            report, err_r = (None, None)
            r_items = []
        agg = _aggregate_report(r_items)
        return {
            "analysis_type": "owner_performance",
            "owner_role": role or "am+bd",
            "owner_user_id": str(uid),
            "owner_name": params.get("owner_name"),
            "advertiser_count": len(adv_ids),
            "advertiser_ids": adv_ids,
            "time_range": f"{start_7d} ~ {end}",
            "metric_note": "负责人名下广告主由 /advertisers?am= / ?bd= 解析；消耗经 /report(advertiser_ids) 聚合近 7 日营收/利润/Margin。注：Teensing 无 /advertisers/am/{id} 嵌套路由（实测 404），改走 am/bd 字段过滤。",
            "report_summary": agg,
            "report_rows": _pick_many(r_items,
                ["date", "advertiser_id", "advertiser_name", "campaign_id", "campaign_name",
                 "revenue", "profit", "payout", "clicks", "conversions"], 15),
            "errors": [e for e in (err_r,) if e],
        }

    # ---------------------------------------------------------------
    # 场景 14：交叉维度（≥2 个实体联合过滤，各维度取交集 AND）
    #   例：广告主×渠道 / 负责人×包 / Campaign×渠道 / 包×渠道
    # ---------------------------------------------------------------
    elif analysis_type == "cross_dimension":
        cid = params.get("campaign_id")
        aid = params.get("advertiser_id")
        pid = params.get("publisher_id")
        pkg = params.get("package_name")
        oid = params.get("owner_user_id")
        orole = params.get("owner_role")
        cross_dims = params.get("cross_dims") or []

        # 包名 / 负责人 归因到广告主，并与显式 advertiser_id 取交集
        adv_ids = _resolve_cross_advertiser_ids(
            connector, token, pkg=pkg, owner_user_id=oid, owner_role=orole,
            seed_adv_ids=[aid] if aid else None)
        campaign_ids = [str(cid)] if cid else []
        publisher_ids = [str(pid)] if pid else []

        # dimension 选择：覆盖所有参与过滤的实体维度
        dims = []
        if campaign_ids:
            dims.append("campaign")
        if adv_ids:
            dims.append("advertiser")
        if publisher_ids:
            dims.append("publisher")
        dims = dims or ["advertiser"]

        start_7d = (today - timedelta(days=7)).strftime("%Y-%m-%d")
        end = today.strftime("%Y-%m-%d")
        r_params = {"dimensions": ",".join(dims), "date_start": start_7d, "date_end": end,
                    "page": 1, "page_size": 100}
        if adv_ids:
            r_params["advertiser_ids"] = ",".join(adv_ids)
        if publisher_ids:
            r_params["publisher_ids"] = ",".join(publisher_ids)
        if campaign_ids:
            r_params["campaign_ids"] = ",".join(campaign_ids)
        report, err_r = _safe_api_get(connector, "/report", params=r_params, token=token)
        r_items = (report or {}).get("items", []) if isinstance(report, dict) else []
        agg = _aggregate_report(r_items)
        return {
            "analysis_type": "cross_dimension",
            "cross_dims": cross_dims,
            "campaign_id": cid,
            "advertiser_ids": adv_ids,
            "publisher_ids": publisher_ids,
            "package_name": pkg,
            "owner_user_id": oid,
            "owner_role": orole,
            "time_range": f"{start_7d} ~ {end}",
            "metric_note": "交叉维度：将解析到的多个实体（campaign/advertiser/publisher/package/owner）作为联合过滤打 /report（各维度取交集 AND）。package 经 /advertiser-publisher-pkg-maps 归因到广告主、owner 经 /advertisers?am=|?bd= 归因到名下广告主，再与显式 advertiser_id 取交集。",
            "report_summary": agg,
            "report_rows": _pick_many(r_items,
                ["date", "campaign_id", "campaign_name", "advertiser_id", "advertiser_name",
                 "publisher_id", "publisher_name", "revenue", "profit", "payout",
                 "clicks", "conversions", "cvr", "margin_rate"], 15),
            "errors": [e for e in (err_r,) if e],
        }

    # ---------------------------------------------------------------
    # 场景 15：全账户利润/营收汇总（近 N 天，按天维度归集）
    # ---------------------------------------------------------------
    elif analysis_type == "account_profit_rollup":
        # /overview/daily-kpi 是账户级日汇总（近 7 日固定），含 profit；
        # /report 不带实体过滤恒为空，不能再走那条路。
        daily_raw, err_r = _safe_api_get(connector, "/overview/daily-kpi", token=token)
        daily_raw = daily_raw if isinstance(daily_raw, list) else []
        # 优先用问题抽取到的日期范围（如「本月」-> 当月 1 号~今天），否则默认近 7 日
        ds = params.get("date_start")
        de = params.get("date_end")
        if ds and de:
            start, end = str(ds), str(de)
            days = (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days + 1
        else:
            try:
                days = int(params.get("days"))
            except (TypeError, ValueError):
                days = 7
            end = today.strftime("%Y-%m-%d")
            start = (today - timedelta(days=days)).strftime("%Y-%m-%d")

        daily, tot = [], {"revenue": 0.0, "profit": 0.0, "payout": 0.0, "clicks": 0, "conversions": 0}
        for it in daily_raw:
            d = str(it.get("date", ""))
            if not d or d < start or d > end:
                continue
            rev = _to_float(it.get("revenue")); pr = _to_float(it.get("profit"))
            po = _to_float(it.get("payout")); cl = int(_to_float(it.get("clicks")))
            cv = int(_to_float(it.get("conversions")))
            tot["revenue"] += rev; tot["profit"] += pr; tot["payout"] += po
            tot["clicks"] += cl; tot["conversions"] += cv
            daily.append({"date": d, "revenue": round(rev, 2),
                          "profit": round(pr, 2), "payout": round(po, 2),
                          "clicks": cl, "conversions": cv})
        daily.sort(key=lambda x: x["date"])
        return {
            "analysis_type": "account_profit_rollup",
            "time_range": f"{start} ~ {end}",
            "days": days,
            "metric_note": "全账户利润/营收汇总：经 /overview/daily-kpi 按天归集，已含 profit，无需指定实体；"
                           "上游固定返回近 7 日，本地再按请求日期窗口过滤。",
            "total": {k: round(v, 2) if isinstance(v, float) else v for k, v in tot.items()},
            "daily": daily,
            "errors": [err_r] if err_r else [],
        }

    # ---------------------------------------------------------------
    # 场景 16：跨 AM/BD 负责人业绩排名（哪个负责人名下客户收入/利润最高）
    # ---------------------------------------------------------------
    elif analysis_type == "am_leaderboard":
        try:
            days = int(params.get("days"))
        except (TypeError, ValueError):
            days = 7
        end = today.strftime("%Y-%m-%d")
        start = (today - timedelta(days=days)).strftime("%Y-%m-%d")
        # 1) 全量扫描广告主，按 am 字段分组
        advs = _scan_list_pages(connector, "/advertisers", {}, token, max_pages=30)
        by_owner = defaultdict(list)
        for it in advs:
            oid = _coerce_owner_id(it.get("am"))
            if oid is None:
                continue
            by_owner[str(oid)].append(_fmt_id(it.get("id")))
        # 2) 解析 am 名称（/users/options 覆盖有限）
        opts, _ = _safe_api_get(connector, "/users/options", token=token)
        opts = opts if isinstance(opts, list) else []
        name_map = {str(_fmt_id(u.get("id"))): (u.get("real_name") or u.get("name")) for u in opts}
        # 3) 并发逐个负责人名下广告主打 /report 聚合近 N 日利润（封顶 30 个 AM 防失控）
        #    串行逐 AM 取数在 AM 较多时耗时过长（曾触发 125s 超时 504），改为线程池并发。
        rows, errs = [], []
        owners = list(by_owner)[:30]

        def _one_owner(oid):
            adv_ids = by_owner[oid]
            rep, err_r = _safe_api_get(
                connector, "/report",
                params={"dimensions": "advertiser", "date_start": start, "date_end": end,
                        "advertiser_ids": ",".join(adv_ids), "page": 1, "page_size": 100}, token=token)
            r_items = (rep or {}).get("items", []) if isinstance(rep, dict) else []
            agg = _aggregate_report(r_items)["total"]
            return oid, agg, err_r

        with ThreadPoolExecutor(max_workers=min(len(owners), 10)) as ex:
            for oid, agg, err_r in ex.map(_one_owner, owners):
                rows.append({
                    "owner_user_id": oid,
                    "owner_name": name_map.get(oid),
                    "advertiser_count": len(by_owner[oid]),
                    "revenue": agg.get("revenue", 0),
                    "profit": agg.get("profit", 0),
                    "conversions": agg.get("conversions", 0),
                })
                if err_r:
                    errs.append(err_r)
        rows.sort(key=lambda x: x["profit"], reverse=True)
        return {
            "analysis_type": "am_leaderboard",
            "time_range": f"{start} ~ {end}",
            "total_owners_scanned": len(by_owner),
            "owners_ranked": len(rows),
            "metric_note": "跨负责人排名：先全量扫描 /advertisers 按 am 字段分组，再逐个负责人名下广告主打 "
                           "/report 聚合近 N 日利润。仅排序前 30 个负责人（防 API 爆炸）；am 名称经 "
                           "/users/options 解析，覆盖不全时显示 user id。",
            "leaderboard": rows[:15],
            "errors": errs,
        }

    # ---------------------------------------------------------------
    # 场景 17：反向枚举——未配置 AM/BD 负责人的广告主
    # ---------------------------------------------------------------
    elif analysis_type == "advertisers_missing_owner":
        advs = _scan_list_pages(connector, "/advertisers", {}, token, max_pages=30)
        missing = []
        for it in advs:
            if _coerce_owner_id(it.get("am")) is None:
                missing.append({
                    "advertiser_id": _fmt_id(it.get("id")),
                    "advertiser_name": it.get("name"),
                    "status": it.get("status"),
                })
        return {
            "analysis_type": "advertisers_missing_owner",
            "scanned_total": len(advs),
            "missing_owner_count": len(missing),
            "metric_note": "反向枚举：全量扫描 /advertisers，筛 am 字段为空（None/0/空）的广告主。"
                           "扫描上限 30 页=3000 个广告主。",
            "missing_advertisers": missing[:50],
            "errors": [],
        }

    # ---------------------------------------------------------------
    # 场景 18：指标极端排名（点击最大 / 转化率最低 等）
    # ---------------------------------------------------------------
    elif analysis_type == "metric_ranking":
        try:
            days = int(params.get("days"))
        except (TypeError, ValueError):
            days = 7
        end = today.strftime("%Y-%m-%d")
        start = (today - timedelta(days=days)).strftime("%Y-%m-%d")
        report, err_r = _safe_api_get(
            connector, "/report",
            params={"dimensions": "campaign", "date_start": start, "date_end": end,
                    "page": 1, "page_size": 100}, token=token)
        r_items = (report or {}).get("items", []) if isinstance(report, dict) else []
        # 分页扫描（封顶 10 页=1000 行，非全量 Campaign）
        for pg in range(2, 11):
            more, _ = _safe_api_get(
                connector, "/report",
                params={"dimensions": "campaign", "date_start": start, "date_end": end,
                        "page": pg, "page_size": 100}, token=token)
            its = (more or {}).get("items", []) if isinstance(more, dict) else []
            if not its:
                break
            r_items.extend(its)
            if len(its) < 100:
                break
        # 合并为每 Campaign 累计，计算 CVR=conversions/clicks
        camp = {}
        for it in r_items:
            cid = _fmt_id(it.get("campaign_id"))
            if not cid:
                continue
            c = camp.setdefault(cid, {"campaign_id": cid, "campaign_name": it.get("campaign_name"),
                                      "clicks": 0, "conversions": 0, "revenue": 0.0, "profit": 0.0})
            c["clicks"] += int(_to_float(it.get("clicks")))
            c["conversions"] += int(_to_float(it.get("conversions")))
            c["revenue"] += _to_float(it.get("revenue"))
            c["profit"] += _to_float(it.get("profit"))
        for c in camp.values():
            c["cvr"] = round(c["conversions"] / c["clicks"], 4) if c["clicks"] else 0.0
            c["revenue"] = round(c["revenue"], 2)
            c["profit"] = round(c["profit"], 2)
        camps_sorted = list(camp.values())
        top_clicks = sorted(camps_sorted, key=lambda x: x["clicks"], reverse=True)[:10]
        with_clicks = [c for c in camps_sorted if c["clicks"] > 0]
        bottom_cvr = sorted(with_clicks, key=lambda x: x["cvr"])[:10]
        top_click_ids = {c["campaign_id"] for c in top_clicks}
        high_click_low_cvr = [c for c in bottom_cvr if c["campaign_id"] in top_click_ids]
        return {
            "analysis_type": "metric_ranking",
            "time_range": f"{start} ~ {end}",
            "scanned_campaign_rows": len(r_items),
            "metric_note": "指标极端排名：/report(dimensions=campaign) 按天归集后合并为每 Campaign 累计，"
                           "计算 CVR=conversions/clicks。扫描上限 10 页=1000 行（非全量 Campaign）；"
                           "点击榜取前 10，转化最低榜取 CVR 最低前 10（仅含有效点击）。"
                           "高点击低转化=同时出现在两榜的 Campaign。",
            "top_by_clicks": top_clicks,
            "lowest_cvr": bottom_cvr,
            "high_click_low_cvr": high_click_low_cvr,
            "errors": [err_r] if err_r else [],
        }

    else:
        raise ValueError(
            f"未知的 analysis_type={analysis_type!r}；"
            "支持: daily_summary / scaling_opportunity / finance_check / account_overview / "
            "publisher_deepdive / scaling_capacity / campaign_detail / advertiser_deepdive / "
            "traffic_policy_check / kpi_compare / campaign_ranking / pkg_deepdive / "
            "owner_performance / cross_dimension / account_profit_rollup / am_leaderboard / "
            "advertisers_missing_owner / metric_ranking"
        )


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def _to_float(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _change_metric(item: dict) -> float:
    """取 campaign 环比变化值：优先利润环比(profit_change)，缺失时退到营收环比(revenue_change)。"""
    if not isinstance(item, dict):
        return 0.0
    for key in ("profit_change", "revenue_change"):
        v = item.get(key)
        if v is not None and v != "":
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
    return 0.0


def _pick(item, keys):
    """从 dict 中抽取指定字段子集，便于裁剪后透传给 LLM。"""
    if not isinstance(item, dict):
        return item
    return {k: item.get(k) for k in keys}


def _pick_many(items, keys, limit: Optional[int] = None):
    out = []
    for it in (items or []):
        out.append(_pick(it, keys))
        if limit and len(out) >= limit:
            break
    return out


def _monthly_from_daily(items):
    """把按天的趋势序列本地聚合为按月汇总序列（每月对营收/点击/转化做 SUM）。

    用于长周期（>35 天）下钻：避免逐日 100+ 点撑爆 prompt 与取数超时，
    同时仍保留「月度变化」所需的粒度。

    关键修复：必须按月求和，不能用「当月最后一天」代替整月——否则会严重低估
    （如 7 月整月 3699.55 被压成 7-31 单日 13.0）。cvr / margin_rate 由汇总值
    重算，避免拿到单日比率。time_label 形如 2026-07-01（当月首日）标明为月度桶。
    """
    by_month = {}
    for it in (items or []):
        tl = str(it.get("time_label") or it.get("date") or "")
        m = re.search(r"(?:(\d{4})-)?(\d{2})-(\d{2})", tl)
        if not m:
            continue
        y = m.group(1) or str(datetime.now().year)
        mk = f"{y}-{m.group(2)}"  # 月份 key
        b = by_month.setdefault(mk, {
            "revenue": 0.0, "payout": 0.0, "clicks": 0.0,
            "conv": 0.0, "has_conv": False,
        })
        b["revenue"] += _to_float(it.get("revenue"))
        b["payout"] += _to_float(it.get("payout"))
        b["clicks"] += _to_float(it.get("clicks"))
        if it.get("conversions") is not None:
            b["conv"] += _to_float(it.get("conversions"))
            b["has_conv"] = True
        elif it.get("cvr") is not None and it.get("clicks") is not None:
            # 上游未回 conversions 时，用 cvr(=conv/clicks*100) 反推后累加
            b["conv"] += _to_float(it.get("cvr")) * _to_float(it.get("clicks")) / 100.0

    out = []
    for mk in sorted(by_month):
        b = by_month[mk]
        rev = b["revenue"]; pay = b["payout"]; clk = b["clicks"]; conv = b["conv"]
        cvr = (conv / clk * 100) if clk > 0 else 0.0
        margin = ((rev - pay) / rev * 100) if rev > 0 else 0.0
        y, mo = mk.split("-")
        out.append({
            "time_label": f"{y}-{mo}-01",
            "revenue": round(rev, 4),
            "clicks": int(clk),
            "cvr": round(cvr, 4),
            "margin_rate": round(margin, 4),
            "payout": round(pay, 4),
        })
    return out


def _months_between(ds_str: str, de_str: str):
    """返回覆盖 [ds, de] 区间内所有自然月的 (year, month) 元组列表（含首尾）。"""
    d0 = datetime.strptime(ds_str, "%Y-%m-%d")
    d1 = datetime.strptime(de_str, "%Y-%m-%d")
    out, y, m = [], d0.year, d0.month
    while (y, m) <= (d1.year, d1.month):
        out.append((y, m))
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return out


def _month_window(y: int, m: int, de_str: str):
    """返回某自然月的取数窗口 [起始日, 截止日]；截止日不超过 de_str（处理当前未完结月）。"""
    last = calendar.monthrange(y, m)[1]
    d1 = datetime.strptime(de_str, "%Y-%m-%d")
    end = datetime(y, m, last)
    if end > d1:
        end = d1
    return f"{y}-{m:02d}-01", end.strftime("%Y-%m-%d")


def _camp_status(c):
    """从 campaign 主数据抽取人类可读状态名，兼容多种上游字段命名。

    上游不同接口对状态的命名不一致：/advertisers/campaign-daily-kpi 用
    campaign_status_name，/campaigns 可能用 status/status_name。统一抽取，
    避免 LLM 看到的 status 全为 null。
    """
    if not isinstance(c, dict):
        return None
    for k in ("campaign_status_name", "status_name", "campaign_status", "status"):
        v = c.get(k)
        if v is not None and v != "":
            return v
    return None


# campaign 状态数字 -> 人类可读名（实测映射：1=Active / 3=Stop；0/2 等按常见语义兜底）。
# /campaigns 目录接口只回 status 数字且 status_name 恒为空，故需此映射把数字转成
# 与 campaign-daily-kpi 的 campaign_status_name（Active/Stop…）一致的可读值。
_CAMPAIGN_STATUS_LABELS = {0: "Unknown", 1: "Active", 2: "Paused", 3: "Stop"}


def _camp_status_label(st):
    """把 /campaigns 返回的 status 数字（或已有的可读名）统一成可读状态字符串。"""
    if st is None:
        return None
    if isinstance(st, str):
        return st if st != "" else None  # 已是可读名（如 Active/Stop）
    try:
        return _CAMPAIGN_STATUS_LABELS.get(int(st), f"status_{int(st)}")
    except (TypeError, ValueError):
        return None


def _advertiser_deepdive_prompt_view(ctx: dict) -> dict:
    """为 LLM prompt 精简 advertiser_deepdive 上下文：月度趋势优先、日 KPI 压缩。

    背景：原始返回的 daily_kpi（旗下 Campaign 日级明细）体量远大于 campaign_trends，
    按 dict 顺序序列化时把 14000 字截断预算吃光，导致 campaign_trends（真正回答
    「7-10 月逐 Campaign 月度对比」的数据）被截断，LLM 只能看到 10-08~10-14 快照而
    误报「7/8/9 月无数据」。本函数把『按月聚合趋势』提到最前、把日 KPI 压缩为
    带名称映射的近期快照，确保答案数据不被截断。
    """
    daily_kpi = ctx.get("daily_kpi") or {}
    campaigns = daily_kpi.get("campaigns") or []
    summary = ctx.get("campaign_summary") or []
    master = ctx.get("campaign_master") or {}
    trends = ctx.get("campaign_trends") or {}
    trend_ids = set(str(k) for k in trends.keys())

    # 三类来源按 id 归并：master(/campaigns, 权威 status/name) > campaigns(/advertisers/campaign-daily-kpi, 近期活动) > summary(/report 全区间汇总)
    camp_by_id = {str(c.get("campaign_id")): c for c in campaigns if c.get("campaign_id")}
    sum_by_id = {str(c.get("campaign_id")): c for c in summary if c.get("campaign_id")}
    mst_by_id = {str(k): v for k, v in master.items()} if isinstance(master, dict) else {}

    # 名称 / 状态映射：master 优先，保证头部 campaign 的 status 不再为 null
    name_map, status_map = {}, {}
    for src in (mst_by_id, camp_by_id, sum_by_id):
        for cid, c in src.items():
            nm = c.get("name") or c.get("campaign_name")
            if cid not in name_map and nm:
                name_map[cid] = nm
            if cid not in status_map:
                st = _camp_status(c)
                if st is not None:
                    status_map[cid] = st

    def _pick_fields(src_c, fallback_c):
        fc = fallback_c or {}
        return {
            "revenue": src_c.get("revenue") if src_c.get("revenue") is not None
                        else fc.get("revenue"),
            "clicks": src_c.get("clicks") if src_c.get("clicks") is not None
                       else fc.get("clicks"),
            "conversions": src_c.get("conversions") if src_c.get("conversions") is not None
                           else fc.get("conversions"),
            "payout": src_c.get("payout") if src_c.get("payout") is not None
                       else fc.get("payout"),
            "cap": src_c.get("cap") if src_c.get("cap") is not None
                    else fc.get("cap"),
            "monthly_cap": src_c.get("monthly_cap") if src_c.get("monthly_cap") is not None
                           else fc.get("monthly_cap"),
            "click_cap": src_c.get("click_cap") if src_c.get("click_cap") is not None
                          else fc.get("click_cap"),
        }

    # 快照只保留有月度趋势的 campaign，避免 2000+ 行撑爆 prompt。
    # 优先用 summary（长周期新路径主数据源，含全区间 revenue），再补 master/campaigns 的 status 与明细。
    compact_campaigns = []
    seen = set()
    for cid, s in sum_by_id.items():
        if cid not in trend_ids or cid in seen:
            continue
        base = mst_by_id.get(cid) or camp_by_id.get(cid) or {}
        compact_campaigns.append({
            "campaign_id": s.get("campaign_id"),
            "name": name_map.get(cid) or s.get("campaign_name"),
            "status": status_map.get(cid),
            **_pick_fields(s, base),
        })
        seen.add(cid)
    # 其余趋势 campaign 从 master / campaigns 兜底（回退路径或 summary 未覆盖者）
    for cid in trend_ids:
        if cid in seen:
            continue
        c = mst_by_id.get(cid) or camp_by_id.get(cid)
        if not c:
            continue
        compact_campaigns.append({
            "campaign_id": c.get("campaign_id"),
            "name": name_map.get(cid) or c.get("name") or c.get("campaign_name"),
            "status": status_map.get(cid),
            **_pick_fields(c, c.get("total") or {}),
        })
        seen.add(cid)
    # 月度趋势：把 campaign 名称并入每个点，便于 LLM 关联阅读（这是答案主体）
    compact_trends = {}
    for cid, series in trends.items():
        nm = name_map.get(str(cid))
        compact_trends[str(cid)] = {"name": nm, "monthly": series}
    return {
        "advertiser_id": ctx.get("advertiser_id"),
        "date_range": ctx.get("date_range"),
        "long_span": ctx.get("long_span"),
        "profile": ctx.get("profile"),
        "campaign_trends_monthly": compact_trends,  # 优先：真正回答 7-10 月对比
        "campaigns_snapshot": compact_campaigns,    # 压缩后的近期快照 + 名称映射
        "errors": ctx.get("errors"),
    }


def _pct_delta(today: Optional[dict], yesterday: Optional[dict]) -> dict:
    """计算今日相对昨日的环比（仅对数值字段）。"""
    out = {}
    if not isinstance(today, dict) or not isinstance(yesterday, dict):
        return out
    for key in ("revenue", "profit", "payout", "clicks", "conversions"):
        a, b = _to_float(today.get(key)), _to_float(yesterday.get(key))
        if b != 0:
            out[key] = round((a - b) / b * 100, 2)
    return out


# 已知「名称字段 -> id 字段」配对：把 id 追加到名称后（如 "Nike MX (5832106)"），
# 覆盖 campaign / publisher / advertiser 三类实体，以及主数据目录通用的 name/id。
_NAME_ID_PAIRS = (
    ("campaign_name", "campaign_id"),
    ("publisher_name", "publisher_id"),
    ("advertiser_name", "advertiser_id"),
    ("name", "id"),  # /campaigns、/publishers、/advertisers 主数据目录
)


def _fmt_id(v) -> str:
    """把 id 规整成字符串；整型数值去掉 .0（如 5832106.0 -> '5832106'）。"""
    if v is None or v == "":
        return ""
    try:
        f = float(v)
        if f.is_integer():
            return str(int(f))
    except (TypeError, ValueError):
        pass
    return str(v)


def _enrich_names_with_ids(obj):
    """递归遍历上下文，给所有 (name, id) 配对的字段把 id 追加到名称后。

    仅增强 name 字段（"name (id)"），不改 id 字段本身（前端可能单独依赖 id 做跳转/动作）。
    """
    if isinstance(obj, dict):
        for name_field, id_field in _NAME_ID_PAIRS:
            if name_field in obj and id_field in obj:
                nm = obj.get(name_field)
                idv = _fmt_id(obj.get(id_field))
                if not nm or not idv:
                    continue
                obj[name_field] = f"{nm} ({idv})"
        for v in obj.values():
            _enrich_names_with_ids(v)
    elif isinstance(obj, list):
        for v in obj:
            _enrich_names_with_ids(v)
    return obj


def _build_user_prompt(analysis_type: str, ctx: dict) -> str:
    """把结构化上下文拼成给 LLM 的 user prompt。

    注意：这里只透传分析所需字段，不做任何业务判定（判定交给 LLM + 本模块红线）。
    """
    intro = {
        "daily_summary": "以下是昨日/今日大盘与排名数据，请输出绩效复盘简报。",
        "scaling_opportunity": "以下是近 7 天按利润排序的 Campaign/Publisher 报表与质量数据，请挖掘放量潜力。",
        "finance_check": "以下是月度报表（含 revenue、payout、calc_revenue 等字段；若用户问趋势，还会提供近 N 个月聚合的 monthly_trend）。请按用户问题作答：若问营收与支出/收支趋势，先看 monthly_trend 给出逐月总计、环比变化与走势，再列明细；若问对账，则分析对账差异与毛利趋势。",
        "account_overview": "以下是 Campaign/Advertiser 主数据目录与广告主维度排名，请输出账户全景概览。注意：campaign 总量达数百万，下方 active/inactive/missing_cap 仅来自首页 100 条抽样，不能代表全局占比；全局规模请看 campaign_total/advertiser_total，头部广告主请看 top_advertisers_by_revenue。",
        "publisher_deepdive": "以下是 Publisher 渠道目录与扣量/质量率数据，请对比各渠道质量风险（reject/q1/q2 扣量、回传缺口），指出需核查的渠道。",
        "scaling_capacity": "以下是近 7 日各 Campaign 利润/Margin 与各自的 Cap 设置，请评估哪些 Campaign 有放量空间（盈利高 Margin 但 Cap 偏低）、哪些 Cap 被浪费（亏损仍挂 Cap）。",
        "campaign_detail": "以下是单个 Campaign 的配置、质量时序、CTIT/ETIT 分布与指标趋势，请做微观下钻分析（漏斗/事件质量/放量空间）。",
        "advertiser_deepdive": "以下是广告主档案、旗下 Campaign 的窗口营收/利润快照（revenue/payout/profit 来自 report_hour_new 真实营收字段，非月结算账单 report_month）与日 KPI 趋势。campaigns_snapshot 含每个 Campaign 的 cap/monthly_cap/click_cap 上限值——注意业务上 **cap 就是预算、预算就是 cap**，二者是同一概念，不要说「没有 budget 字段」。可用这些上限值对比窗口内实际 conversions/clicks 判「cap 是否跑满（预算是否触顶）」；若要判「预算是否被人为调低」，需要历史 cap 序列对比，而当前快照只有当下上限（无历史），这点需如实说明不可直接判定，但不要把 cap 说成不存在。请分析该广告主本月为何下降（流量/转化效率/停投/cap 触顶/预算收紧），并明确区分「可判定（含数据）」与「不可判定（数据缺失）」两类结论。",
        "traffic_policy_check": "以下是该渠道/活动的映射、替换与屏蔽规则，请核查流量策略配置是否完整、是否存在风险。",
        "kpi_compare": "以下是该 Campaign 的指标趋势与同期对比，请分析波动原因与环比变化。",
        "campaign_ranking": "以下是各 Campaign 的环比涨跌榜（rising/falling，字段含 campaign_id、campaign_name、revenue、revenue_change、profit_change）。"
        "若上下文含 daily=true：这是『日环比』——由 report_hour_new 按 (date,campaign) 聚合得出，对比 date_prev → date_curr 两天逐 Campaign 利润/营收日环比；"
        "排序优先看 profit_change_pct（利润环比百分比），缺失时退 revenue_change_pct。请找出利润环比下滑最快的 Campaign，给出 campaign_id、名称、profit_change_pct、revenue_change_pct 与可能原因。"
        "若不含 daily 字段：这是 fluctuation 的『月度环比』（最近两已结月），同理优先利润环比。",
        "pkg_deepdive": "以下是该包名在系统中的归属（广告主/渠道映射）与近 7 日跨 Campaign 营收/利润/Margin 表现，请分析该包的跑量情况、主要投放渠道与转化效率，并说明数据口径（来自 pkg-maps 归因 + /report 聚合，非单 campaign 视角）。",
        "owner_performance": "以下是该 AM/BD 负责人名下所有广告主近 7 日的消耗与利润表现，请汇总其业绩（总营收/利润、头部广告主、异常项），并说明数据口径（/advertisers?am|bd= 解析名下广告主 + /report 聚合）。",
        "cross_dimension": "以下是多个实体维度的交叉切片（近 7 日，各维度取交集 AND）。请围绕【交叉维度】作答：先说明本次是哪几个维度交叉、过滤后样本量，再给出联合视角下的营收/利润/Margin、头部明细（用表格），并指出交叉后暴露的结构性问题（如某广告主在某渠道集中、某负责人客户转化差）。数据口径：package 经 pkg-maps 归因到广告主、owner 经 /advertisers?am|bd= 归因到名下广告主，再与显式 advertiser_id 取交集后联合打 /report。",
        "account_profit_rollup": "以下是全账户近 N 天（按天维度）的利润/营收/点击/转化汇总，含每日明细与总计。请输出账户级利润复盘：先给总计（营收/利润/消耗/点击/转化），再列每日走势，指出盈利与否与异常日。数据口径：/report(dimensions=date) 账户级归集，不限单一实体。",
        "am_leaderboard": "以下是跨 AM/BD 负责人的业绩排名（按近 N 日利润排序），含每个负责人的广告主数、营收、利润。请输出负责人业绩榜：先给 Top 负责人（带 owner id/名称），指出收入利润最高的负责人，再说明数据口径（全量 /advertisers 按 am 分组 + /report 聚合，仅排前 30 个负责人，am 名称可能仅显示 id）。",
        "advertisers_missing_owner": "以下是未配置 AM 负责人的广告主清单（反向枚举）。请直接列出缺失 AM 的广告主（id + 名称），给出缺失数量与扫描总量，并建议运营补全负责人配置。数据口径：全量扫描 /advertisers，筛 am 为空。",
        "metric_ranking": "以下是 Campaign 维度的指标极端排名：点击榜 Top10、转化率(CVR)最低 Top10，以及同时高点击低转化的 Campaign。请找出「点击最大但转化最低」的 Campaign（用 campaign_id），说明其点击量与 CVR，并给出优化建议。数据口径：/report(dimensions=campaign) 合并每 Campaign 累计，CVR=conversions/clicks，扫描上限 1000 行非全量。",
    }.get(analysis_type, "请基于以下数据做商业分析。")

    return (
        f"{intro}\n\n"
        f"分析类型: {analysis_type}\n\n"
        f"```json\n{_compact_json(ctx)}\n```\n\n"
        "请严格按 System Prompt 的结构化版式输出分析简报（固定章节 + 必要时用表格）。"
    )


def _compact_json(obj, max_len: int = 6000) -> str:
    import json
    try:
        s = json.dumps(obj, ensure_ascii=False, indent=2, default=str)
    except TypeError:
        s = str(obj)
    return s if len(s) <= max_len else s[:max_len] + "\n... (上下文已截断)"


# ---------------------------------------------------------------------------
# 编排：数据加载 -> LLM 简报
# ---------------------------------------------------------------------------

def process_data_analysis_query(
    analysis_type: str,
    connector,
    llm,
    token: Optional[str] = None,
    params: Optional[dict] = None,
    operator_id: str = "anonymous",
    token_mode: str = "system",
) -> dict:
    """端到端执行一次数据分析。

    - connector: TeensingDataConnector 实例（提供 api_get）
    - llm: 实现 complete(system, user, json_mode=False) -> str 的客户端
           注意：BI 简报用 json_mode=False 返回 Markdown 文本
    - token: 上游 saas_v3.0 取数用的 access_token（运营个人 token，缺失时为
             TESS_SYSTEM_TOKEN 兜底）；按携带者权限决定能看到的数据范围。
    - operator_id / token_mode: 审计字段，原样回显到 context_summary。
    """
    ctx = fetch_bi_analysis_context(connector, analysis_type, token=token, params=params)
    ctx = _enrich_names_with_ids(ctx)  # 名称追加 (id)，便于核对实体
    user_prompt = _build_user_prompt(analysis_type, ctx)
    report = llm.complete(BI_SYSTEM_PROMPT, user_prompt, json_mode=False)
    return {
        "analysis_type": analysis_type,
        "report": report,
        "context_summary": {
            "analysis_type": ctx.get("analysis_type"),
            "date_or_month": ctx.get("date") or ctx.get("report_month") or ctx.get("time_range"),
            "errors": ctx.get("errors", []),
            "operator_id": operator_id,
            "token_mode": token_mode,  # "user"=按运营个人 token 取数; "system"=全局兜底
            "llm_usage": llm_last_usage(llm),  # 本次 LLM 调用用量（计费/成本分析）
        },
    }


# ---------------------------------------------------------------------------
# 自然语言问答（Tess AI Assistant 对话接口 /tess/ask）
# ---------------------------------------------------------------------------

ASK_SYSTEM_PROMPT = """你叫 Tess，是 Teensing 平台的专属 AdTech 智能数据分析助手。\
用户会用自然语言提问关于投放、营收、Campaign、渠道、异常诊断等业务问题。

请根据【下方提供的 Teensing 业务数据上下文】用简体中文作答：
- 观点先行：先给结论，再用数据支撑，最后给可执行建议；
- 数据必须来自上下文，严禁编造上下文里没有的数字、Campaign 名或实体；
- 若上下文不足以回答，明确说明「数据不足，暂无法确认」，不要臆测；
- 实体名称已附带 (id)，引用 Campaign / Publisher / Advertiser 时务必保留其 (id)，便于定位核对。
- 若回答涉及多个实体或多项数值对比，**优先用 Markdown 表格**呈现（列示例：| 实体 (id) | 指标 | 数值 |），避免用成段文字堆叠。
- 回答控制在 400 字以内，语气专业、简洁，禁止客套寒暄。
"""


# ---------------------------------------------------------------------------
# /tess/ask 深度下钻：可选 analysis_type（显式透传 OR 后端关键词推断）+ 浅层兜底
# ---------------------------------------------------------------------------

# 与 /tess/analytics 共用同一套深度取数层（fetch_bi_analysis_context）
ANALYSIS_TYPES = {
    "daily_summary",
    "scaling_opportunity",
    "finance_check",
    "account_overview",
    "publisher_deepdive",
    "scaling_capacity",
    "campaign_detail",
    "advertiser_deepdive",
    "traffic_policy_check",
    "kpi_compare",
    "campaign_ranking",
    "pkg_deepdive",
    "owner_performance",
    "cross_dimension",
    "account_profit_rollup",
    "am_leaderboard",
    "advertisers_missing_owner",
    "metric_ranking",
}

# 关键词路由表（优先级自上而下：先匹配更具体的类型）。
# 英文关键词统一小写匹配；中文不区分大小写。
_ANALYSIS_KEYWORDS: list = [
    # 反向枚举优先于「广告主」通用词：避免「哪些广告主没有配置am」被 advertiser_deepdive 抢走
    ("advertisers_missing_owner", ["没有配置am", "未配置am", "哪些广告主没有", "未分配am",
                                   "am为空", "没有负责人", "没有配置负责人", "缺am", "没有am"]),
    ("scaling_capacity", ["容量", "cap", "放量空间", "还能放", "预算上限", "放量容量", "容量评估"]),
    # account_profit_rollup 必须排在 finance_check 之前：两者都含「毛利/利润」语义，
    # 但 finance_check 依赖 report_month 月度预聚合表——当月（未结账）返回全 0；
    # 「本月利润/本月毛利润/裸毛利」等当前月/滚动口径必须走 account_profit_rollup
    # （/overview/daily-kpi 含近 7 日+当月迄今数据），否则会判「数据不足」。
    # 仅带「趋势/对账/月度」强信号的毛利问法（毛利趋势/毛利对账）仍走 finance_check 月度报表，
    # 由 _resolve_profit_route 在命中 account_profit_rollup 后改判回 finance_check。
    ("account_profit_rollup", ["毛利", "毛利多少", "毛利情况", "毛利是多少", "毛利咋样", "本月毛利", "这个月毛利", "最近两周", "近两周", "近两周利润", "最近两周利润", "两周利润",
                               "两周的", "近期利润", "利润汇总", "总利润",
                               "整体利润", "全账户利润", "账户利润", "利润总计", "利润总览",
                               "本月利润", "本月利润多少", "本月利润是多少", "利润多少",
                               "本月毛利润", "本月的利润", "本月利润吗",
                               "这个月利润", "上月利润", "上月毛利润", "毛利润"]),
    ("finance_check", ["对账", "结算", "营收核对", "对账差异", "月报", "财务", "month", "invoice",
                       "本月营收", "本月支出", "月度营收", "月度支出", "营收与支出", "营收趋势",
                       "支出趋势", "营收支出", "收支趋势", "月度收支",
                       "毛利趋势", "毛利走势", "毛利月度", "毛利对账", "毛利环比", "毛利变化"]),
    ("publisher_deepdive", ["渠道详情", "渠道明细", "渠道下钻", "这个渠道", "某个渠道",
                            "渠道表现", "渠道趋势", "publisher", "媒体质量", "扣量", "作弊", "渠道质量"]),
    ("account_overview", ["账户全景", "整体大盘", "总览", "概览", "全景", "account overview",
                          "广告主大盘", "广告主数据", "广告主排名", "广告主排行", "广告主列表",
                          "渠道大盘", "渠道数据", "渠道排名", "渠道排行", "渠道列表",
                          "campaign大盘", "campaign数据", "campaign排名", "campaign排行",
                          "活动数据", "活动大盘", "全盘", "全盘数据"]),
    # campaign_ranking 必须排在 daily_summary 之前：「昨天/昨日 + 排名意图」会被 daily_summary 的
    # 时间词（昨日/昨天）抢占，导致"昨天哪个campaign下滑最快"误判成每日复盘。排名类是更具体的意图，
    # 优先命中；纯"昨天营收怎么样"（不含排名词）仍走 daily_summary。
    ("campaign_ranking", ["利润环比下滑", "利润下滑", "营收下滑", "环比下滑", "下滑最快", "跌幅最大", "掉得最快", "降幅最大", "哪个campaign", "哪个活动", "哪个 campaign", "谁掉得最快", "利润下降最快", "营收下降最快"]),
    ("daily_summary", ["复盘", "每日", "昨日", "昨天", "日报", "今日表现", "daily summary"]),
    ("scaling_opportunity", ["放量", "扩量", "加预算", "增长机会", "潜力", "机会", "加大投放", "scale"]),
    ("campaign_detail", ["ctit", "etit", "漏斗", "转化时间", "事件质量", "活动详情", "单活动", "campaign详情"]),
    # am_leaderboard 必须排在 advertiser_deepdive 之前：「哪个AM负责的客户」会命中 advertiser_deepdive 的「客户」词
    ("am_leaderboard", ["哪个am", "am排名", "am业绩", "业绩排行", "am排行", "谁的利润最高",
                        "am业绩排名", "业绩最高", "am业绩排行", "am业绩盘点"]),
    ("advertiser_deepdive", ["广告主详情", "广告主明细", "广告主下钻", "这个广告主", "某个广告主",
                             "广告主表现", "广告主趋势", "advertiser", "主户", "客户详情", "这个客户"]),
    ("traffic_policy_check", ["替换渠道", "切量", "切流量", "流量策略", "屏蔽", "block", "replace", "映射", "渠道映射"]),
    ("metric_ranking", ["点击最大", "点击最高", "转化率最低", "转化最低", "高点击低转化",
                        "点击和转化", "点击榜", "转化榜", "点击最多转化最差"]),
    ("pkg_deepdive", ["包名", "这个包", "应用包", "包的表现", "包跑量", "package", "pkg"]),
    ("owner_performance", ["负责人名下", "am 名下", "bd 名下", "名下客户", "名下广告主", "业绩盘点", "手上的客户", "负责的渠道"]),
    # 注意：故意不含「环比」——"利润环比下滑最快"等排名问法的"环比"会被 kpi_compare
    # 误伤，导致被判成多子目标并强制 LLM 答未问的子目标。排名类已由 campaign_ranking 覆盖；
    # kpi_compare 仅用于有明确对比/趋势意图（且通常需要具体 campaign_id 走实体路由）。
    ("kpi_compare", ["对比", "波动", "暴跌", "暴涨", "trend", "对比昨日"]),
]

# 通用实体下钻类型：仅作"给我这个实体的明细"兜底。复合问题去重时，
# 若同业务域已命中更具体的类型（如 am_leaderboard / advertisers_missing_owner /
# campaign_ranking 等），则抑制这些通用 drill，避免重复取数、干扰 LLM。
_ANALYSIS_DOMAIN: dict = {
    "advertisers_missing_owner": "advertiser",
    "am_leaderboard": "advertiser",
    "owner_performance": "advertiser",
    "advertiser_deepdive": "advertiser",
    "publisher_deepdive": "publisher",
    "campaign_detail": "campaign",
    "campaign_ranking": "campaign",
    "pkg_deepdive": "package",
    "account_profit_rollup": "account",
    "account_overview": "account",
    "metric_ranking": "metric",
    "finance_check": "finance",
    "scaling_capacity": "scaling",
    "scaling_opportunity": "scaling",
    "traffic_policy_check": "traffic",
    "daily_summary": "daily",
    "kpi_compare": "kpi",
}
_GENERIC_DRILL = {"advertiser_deepdive", "publisher_deepdive", "campaign_detail", "pkg_deepdive"}

# 裸「毛利」已上移 account_profit_rollup；但带以下强信号的毛利问法语义是「逐月走势/对账」，
# 应回到 finance_check 月度报表（report_month 才有逐月聚合与对账口径），而非账户近 7 日滚动。
_FINANCE_TREND_SIGNALS = ("趋势", "走势", "月度", "月报", "对账", "结算", "环比", "逐月", "每月", "历史", "变化")


def _resolve_profit_route(atype: str, q: str) -> str:
    """account_profit_rollup 命中（含裸「毛利」）但问题带趋势/对账强信号时，改判 finance_check。"""
    if atype == "account_profit_rollup" and any(s in q for s in _FINANCE_TREND_SIGNALS):
        return "finance_check"
    return atype


def infer_analysis_type(question: str) -> Optional[str]:
    """用轻量关键词把自然语言问题映射到深度 analysis_type。

    命中即返回对应类型；都不命中返回 None（调用方应退回浅层全局上下文）。
    关键词路由不发起额外 LLM 调用，零成本、确定性、可预期。
    后续可升级为 LLM 路由（更准但多一次推理开销）。
    """
    if not question:
        return None
    q = question.lower()
    qn = re.sub(r"\s+", "", q)  # 去空格版本：兼容「哪个 AM」vs「哪个am」等带空格写法
    for atype, kws in _ANALYSIS_KEYWORDS:
        for kw in kws:
            k = kw.lower()
            if k in q or k.replace(" ", "") in qn:
                return _resolve_profit_route(atype, q)
    return None


def infer_all_analysis_types(question: str) -> list:
    """与 infer_analysis_type 同表，但返回【所有】命中的 analysis_type（去重、保序）。

    用于复合问题：一句问题含多个意图（如「最近两周利润 + 哪个AM最高 + 点击转化极端 + 缺AM广告主」），
    单路由只取首个会丢意图；本函数把所有命中类型都返回，由 process_question 逐个取数合并上下文。
    """
    if not question:
        return []
    q = question.lower()
    qn = re.sub(r"\s+", "", q)  # 去空格版本：兼容「哪个 AM」vs「哪个am」等带空格写法
    seen, kept_domains, out = set(), set(), []
    for atype, kws in _ANALYSIS_KEYWORDS:
        for kw in kws:
            k = kw.lower()
            if (k in q or k.replace(" ", "") in qn) and atype not in seen:
                atype = _resolve_profit_route(atype, q)
                seen.add(atype)
                dom = _ANALYSIS_DOMAIN.get(atype)
                # 通用实体下钻：同域已命中更具体类型时抑制
                if atype in _GENERIC_DRILL and dom in kept_domains:
                    break
                kept_domains.add(dom)
                out.append(atype)
                break
    return out


def _extract_date_range(q: str):
    """从自然语言抽取时间范围，返回 (date_start, date_end) 或 (None, None)。

    支持：『7,8,9月和10月』『7月到10月』『7-9月』『最近3个月』『2026年7月』等。
    跨年与 YYYY 年 形式一并识别；未识别则返回 None。
    """
    now = datetime.now()
    year = now.year
    # 相对词：本月 / 当月 / 这个月 -> 当月 1 号 ~ 今天（含当月迄今数据）
    if re.search(r"本\s*月|当\s*月|这\s*个\s*月", q):
        return f"{year}-{now.month:02d}-01", now.strftime("%Y-%m-%d")
    # 上月 / 上个月 -> 上一自然月整月
    if re.search(r"上\s*个?\s*月", q):
        first = now.replace(day=1)
        last_prev = first - timedelta(days=1)
        return f"{last_prev.year}-{last_prev.month:02d}-01", last_prev.strftime("%Y-%m-%d")
    # 显式年份：2026年7月、2026年7月到10月
    ym = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月", q)
    year_used = int(ym.group(1)) if ym else year

    # 1) 月份列表 / 区间：7,8,9月和10月 | 7-9月 | 7月到10月
    #    先抓『月』前面的整段数字串（支持逗号/顿号分隔的 7,8,9月），再拆成各月。
    #    用 (?<!\d) 防止长数字（如广告主 ID 1000853）被误吞为月份起点。
    months = []
    for blk in re.findall(r"(?<![\d])([\d,，、\s]{0,15}?\d{1,2})\s*月", q):
        # 只保留合法月份 1-12（过滤长数字如广告主 ID 1000853 被误吞的情况）
        months.extend(int(x) for x in re.findall(r"\d+", blk) if 1 <= int(x) <= 12)
    mrange = re.search(r"(\d{1,2})\s*月\s*(?:到|-|~|至)\s*(\d{1,2})\s*月", q)
    if mrange:
        mn, mx = int(mrange.group(1)), int(mrange.group(2))
    elif months:
        mn, mx = min(months), max(months)
    else:
        mn = mx = None
    if mn and mx and 1 <= mn <= 12 and 1 <= mx <= 12:
        ds = f"{year_used}-{mn:02d}-01"
        if mx == 12:
            de = f"{year_used}-12-31"
        else:
            de = (datetime(year_used, mx + 1, 1) - timedelta(days=1)).strftime("%Y-%m-%d")
        return ds, de

    # 2) 最近 N 个月
    m = re.search(r"(?:最近|近)\s*(\d{1,2})\s*个?\s*月", q)
    if m:
        n = int(m.group(1))
        end = now
        start = end - timedelta(days=30 * n)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")

    # 3) 显式 YYYY年M月（无区间，单月）
    if ym:
        mm = int(ym.group(2))
        ds = f"{year_used}-{mm:02d}-01"
        if mm == 12:
            de = f"{year_used}-12-31"
        else:
            de = (datetime(year_used, mm + 1, 1) - timedelta(days=1)).strftime("%Y-%m-%d")
        return ds, de
    return None, None


def extract_entities(question: str, params: Optional[dict]) -> dict:
    """从自然语言问题中抽取五维实体（Campaign / Advertiser / Publisher / Package / Owner）。

    返回实体 dict（均为已识别的原始值，id 类可能为 None，名称/代号类记录待解析）：
        {
          "campaign_id":   str|None,
          "advertiser_id": str|None, "advertiser_name": str|None,
          "publisher_id":  str|None, "publisher_name": str|None, "channel": str|None,
          "package_name":  str|None,
          "owner_name":    str|None, "owner_role": "am"|"bd"|None,
          "owner_user_id": str|None,
        }
    显性参数（params 里已带的 id）优先级最高，直接采纳。

    注意：仅做「抽取」，不做名称->id 的 API 解析；解析在 resolve_entities 中完成
    （需要 connector）。两条语序都支持：数字+关键字 与 关键字+数字。
    """
    params = params or {}
    q = (question or "").lower()
    out = {
        "campaign_id": None, "advertiser_id": None, "advertiser_name": None,
        "publisher_id": None, "publisher_name": None, "channel": None,
        "package_name": None, "owner_name": None, "owner_role": None,
        "owner_user_id": None, "date_start": None, "date_end": None,
    }
    # 1) 显性参数优先（前端胶囊/显式透传）
    if params.get("campaign_id"):
        out["campaign_id"] = str(params["campaign_id"])
    if params.get("advertiser_id"):
        out["advertiser_id"] = str(params["advertiser_id"])
    if params.get("publisher_id"):
        out["publisher_id"] = str(params["publisher_id"])
    if params.get("package_name"):
        out["package_name"] = str(params["package_name"])
    if params.get("owner_user_id"):
        out["owner_user_id"] = str(params["owner_user_id"])
        out["owner_name"] = params.get("owner_name") or out["owner_name"]
        out["owner_role"] = params.get("owner_role") or out["owner_role"]

    # 通用：关键字在前、数字/代号在后，中间最多 15 个非数字字符（支持夹 id/分隔符）
    KW_BEFORE = r"(?:{kw})[^\d]{{0,15}}?(\d{{4,}})"

    # 2) Campaign（数字+camp / 关键字+数字 / id\d+ 紧贴 ctit/etit）
    if not out["campaign_id"]:
        m = re.search(r"(\d{4,})\s*(?:camp|campaign)\b", q)
        if not m:
            m = re.search(KW_BEFORE.format(kw=r"camp|campaign|cid|campaign_id"), q)
        if m:
            out["campaign_id"] = m.group(1)
        else:
            has_ctit = re.search(r"\b(ctit|etit)\b", q)
            if has_ctit:
                m2 = re.search(r"(?:id|#)\s*(\d{4,})", q)
                if m2:
                    out["campaign_id"] = m2.group(1)

    # 3) Advertiser（adv_数字 / advertiser 数字 / 广告主+名称）
    #    语序同时支持：关键字在前(广告主1000908) 与 数字在前(1000908这个广告主)
    if not out["advertiser_id"]:
        m = (re.search(r"adv[:_\s]*(\d{4,})", q)
             or re.search(r"(\d{4,})\s*(?:adv|advertiser)\b", q)
             or re.search(r"(?:adv|advertiser|广告主|客户)[\s_:：\-]{0,5}(\d{4,})", q)
             or re.search(r"(\d{4,})\s*(?:这个|的)?\s*(?:广告主|客户)", q))
        if m:
            out["advertiser_id"] = m.group(1)
        else:
            # 名称形式：广告主/客户 前或后紧跟 ASCII 名称（如 oppo-mmp-Betty / Adv_xxx）
            m2 = (re.search(r"([A-Za-z0-9][A-Za-z0-9_\-]{2,})\s*(?:这个广告主|的广告主|这个客户|的客户|广告主)", q)
                  or re.search(r"(?:广告主|客户)[\s_:：\-]{0,5}([A-Za-z0-9][A-Za-z0-9_\-]{2,})", q))
            if m2:
                out["advertiser_name"] = m2.group(1)

    # 4) Publisher（pub_数字 / publisher 数字 / 渠道 数字 / sub_mkt 代号 / 渠道+名称）
    if not out["publisher_id"]:
        m = (re.search(r"pub[:_\s]*(\d{2,})", q)
             or re.search(r"(\d{2,})\s*(?:pub|publisher)\b", q)
             or re.search(r"(?:pub|publisher|渠道|媒体)[\s_:：\-]{0,5}(\d{2,})", q))
        if m:
            out["publisher_id"] = m.group(1)
        if not out["publisher_id"] and not out["publisher_name"]:
            # 渠道代号（sub_mkt_X 或 ASCII 代号）或渠道名称；纯 ASCII 限定避免误吞中文词
            m2 = (re.search(r"([A-Za-z0-9_]*sub_mkt[A-Za-z0-9_\-]*)", q)
                  or re.search(r"([A-Za-z0-9][A-Za-z0-9_\-]{2,})\s*(?:这个渠道|的渠道|这个媒体|的媒体|渠道)", q)
                  or re.search(r"(?:渠道|媒体)[\s_:：\-]{0,5}([A-Za-z0-9][A-Za-z0-9_\-]{2,})", q))
            if m2:
                tok = m2.group(1)
                if tok.isdigit():
                    out["publisher_id"] = tok
                elif tok.lower().startswith("sub_mkt") or re.search(r"[A-Za-z]", tok):
                    out["channel"] = tok
                else:
                    out["publisher_name"] = tok

    # 5) Package Name（com.x.y 点分标识符 / pkg: / 包名）
    if not out["package_name"]:
        m = (re.search(r"([a-z][a-z0-9_]*\.[a-z0-9_]+(?:\.[a-z0-9_]+)+)", q)
             or re.search(r"pkg[:\s:]*([\w.]+)", q)
             or re.search(r"包名[^\w]{0,5}([\w.]+)", q))
        if m:
            out["package_name"] = m.group(1)

    # 6) Owner（AM/BD/负责人 + 名称；或「名称 的客户/负责的/手上的/名下」）
    if not out["owner_name"] and not out["owner_user_id"]:
        m = re.search(r"\b(am|bd|负责人)[\s:：]*([\w\u4e00-\u9fa5]+)", q)
        if m:
            role = m.group(1).lower()
            out["owner_role"] = "am" if role == "am" else ("bd" if role == "bd" else None)
            out["owner_name"] = m.group(2)
        else:
            m2 = re.search(r"([\w\u4e00-\u9fa5]+)(?:\s*(?:的客户|负责的|手上|名下|管理))", q)
            if m2:
                out["owner_name"] = m2.group(1)

    # 7) 时间范围（月份列表 / 最近N月 / YYYY年M月）
    ds, de = _extract_date_range(q)
    if ds:
        out["date_start"] = ds
    if de:
        out["date_end"] = de
    return out


def resolve_entities(entities: dict, connector, token: Optional[str] = None) -> dict:
    """把 extract_entities 抽出的名称/代号解析成可下钻的 id（需要 connector 调 API）。

    成功解析则回填对应 *_id 字段；解析失败保持 None，由上层路由决定兜底。
    解析路径（均经实测存在）：
      - 广告主名 -> /advertisers 列表扫描 name 子串（API 的 name/search 过滤无效）
      - 渠道代号 -> /mapping-publisher-channels?channel= 反解 publisher_id
      - 渠道名   -> /publishers 列表扫描 name 子串
      - 负责人名 -> /users/options 扁平用户目录按 name/real_name 子串匹配
    """
    e = dict(entities)

    # 广告主名称 -> id
    if not e.get("advertiser_id") and e.get("advertiser_name"):
        aid = _find_in_list(connector, "/advertisers", e["advertiser_name"], token,
                            id_field="id", name_field="name")
        if aid:
            e["advertiser_id"] = aid

    # 渠道：代号 -> 映射反解；名称 -> 列表扫描
    if not e.get("publisher_id") and (e.get("publisher_name") or e.get("channel")):
        if e.get("channel"):
            ch, _ = _safe_api_get(connector, "/mapping-publisher-channels",
                                  params={"channel": e["channel"], "page": 1, "page_size": 5}, token=token)
            items = (ch or {}).get("items", []) if isinstance(ch, dict) else []
            if items:
                e["publisher_id"] = _fmt_id(items[0].get("publisher_id"))
        if not e.get("publisher_id") and e.get("publisher_name"):
            pid = _find_in_list(connector, "/publishers", e["publisher_name"], token,
                                id_field="id", name_field="name")
            if pid:
                e["publisher_id"] = pid

    # 负责人名称 -> user id
    if not e.get("owner_user_id") and e.get("owner_name"):
        if re.fullmatch(r"\d+", str(e["owner_name"])):
            # 纯数字（如「AM 118」）直接视为 user id，无需查目录
            e["owner_user_id"] = str(e["owner_name"])
        else:
            opts, _ = _safe_api_get(connector, "/users/options", token=token)
            opts = opts if isinstance(opts, list) else []
            target = e["owner_name"].lower()
            for u in opts:
                nm = str(u.get("name") or "").lower()
                rn = str(u.get("real_name") or "").lower()
                if target in nm or target in rn or nm.startswith(target) or rn.startswith(target):
                    e["owner_user_id"] = _fmt_id(u.get("id"))
                    break
    return e


def _find_in_list(connector, path, name, token, id_field="id", name_field="name", max_pages=10):
    """分页扫描某列表接口，按 name 子串匹配返回首个 id（用于名称->id 解析）。"""
    target = (name or "").lower()
    if not target:
        return None
    for pg in range(1, max_pages + 1):
        d, _ = _safe_api_get(connector, path, params={"page": pg, "page_size": 100}, token=token)
        items = (d or {}).get("items", []) if isinstance(d, dict) else []
        if not items:
            break
        for it in items:
            nm = str(it.get(name_field) or "").lower()
            if target in nm or nm.startswith(target):
                return _fmt_id(it.get(id_field))
        if len(items) < 100:
            break
    return None


def _extract_bare_id(question: str):
    """从问题中抽取「裸 ID」：运营只输入一串纯数字（无 adv/pub/camp/广告主/渠道 等前缀）。

    返回 int（纯数字、≥4 位、问题整体就是这串数字）；否则返回 None。
    用 ≥4 位 + 整体纯数字，避免误吞「过去10天」「9月份」之类带量词的问法。
    """
    if not question:
        return None
    m = re.fullmatch(r"\s*(\d{4,})\s*", question.strip())
    return int(m.group(1)) if m else None


def resolve_bare_id(raw_id, connector, token: Optional[str] = None) -> Optional[str]:
    """反查一个纯数字 ID 属于哪一维实体：campaign / advertiser / publisher。

    用于运营只输入裸 ID（无维度前缀）的场景。三张主表 id 均为 int 且 ID 空间不重叠，
    命中即唯一，无需运营确认。任一维度查询异常被隔离（单表报错不影响其它维度探测），
    全部失败/无命中则返回 None（交由上层回退浅层全局兜底）。

    仅 mysql 模式（connector 带 _query）生效；mock / teensing 模式直接返回 None。
    """
    if raw_id is None or not hasattr(connector, "_query"):
        return None
    probes = [
        ("campaign", "SELECT 1 FROM campaign WHERE id = %s LIMIT 1"),
        ("advertiser", "SELECT 1 FROM advertiser WHERE id = %s LIMIT 1"),
        ("publisher", "SELECT 1 FROM publisher WHERE id = %s LIMIT 1"),
    ]
    try:
        rid = int(raw_id)
    except (TypeError, ValueError):
        return None
    for kind, sql in probes:
        try:
            if connector._query(sql, (rid,)):
                return kind
        except Exception:  # noqa: BLE001  单维异常隔离，不阻断其它维度
            continue
    return None


def _coerce_owner_id(v):
    """把 advertiser 记录里的 am/bd 字段归一化为整型 user id（或 None）。

    Teensing 接口 am/bd 可能是 int、dict（含 id 子字段）、字符串或缺失，统一处理：
    缺失 / 空 / 0 -> None；dict -> 取 id；其余尝试转 int。
    """
    if v is None or v == "" or v == 0:
        return None
    if isinstance(v, dict):
        return _coerce_owner_id(v.get("id") or v.get("user_id"))
    try:
        iv = int(v)
    except (TypeError, ValueError):
        return None
    return iv if iv != 0 else None


def _scan_list_pages(connector, path, params, token, max_pages: int = 30):
    """分页扫描列表接口，累计返回所有 items（上限 max_pages 防止失控）。

    用于需要全量枚举的场景（如拉全部广告主筛 am 为空、按 am 分组统计）。
    首页串行确认是否有更多页，之后并发拉取剩余页以提速（避免串行堆叠导致 504）。
    每页固定 page_size=100（API 上限），不足一页即止。
    """
    max_pages = min(max_pages, 30)
    # 首页：确认是否还有下一页
    d0, _ = _safe_api_get(
        connector, path, params={**params, "page": 1, "page_size": 100}, token=token
    )
    first = (d0 or {}).get("items", []) if isinstance(d0, dict) else []
    if not first or len(first) < 100 or max_pages <= 1:
        return first
    all_items = list(first)
    if max_pages <= 1:
        return all_items

    def _one_page(pg):
        d, _ = _safe_api_get(
            connector, path, params={**params, "page": pg, "page_size": 100}, token=token
        )
        return (d or {}).get("items", []) if isinstance(d, dict) else []

    # 并发拉取剩余页（最多 8 并发）
    with ThreadPoolExecutor(max_workers=min(max_pages - 1, 8)) as ex:
        for items in ex.map(_one_page, range(2, max_pages + 1)):
            if not items:
                break
            all_items.extend(items)
            if len(items) < 100:
                break
    return all_items


def _aggregate_report(items):
    """把 /report 多行归集为 total / by_campaign / by_publisher 汇总。"""
    if not items:
        return {"total": {"revenue": 0, "profit": 0, "payout": 0, "clicks": 0, "conversions": 0},
                "by_campaign": [], "by_publisher": []}
    tot = {"revenue": 0.0, "profit": 0.0, "payout": 0.0, "clicks": 0, "conversions": 0}
    by_c, by_p = {}, {}
    for it in items:
        rev = _to_float(it.get("revenue")); pr = _to_float(it.get("profit"))
        po = _to_float(it.get("payout")); cl = int(_to_float(it.get("clicks")))
        cv = int(_to_float(it.get("conversions")))
        tot["revenue"] += rev; tot["profit"] += pr; tot["payout"] += po
        tot["clicks"] += cl; tot["conversions"] += cv
        ckey = _fmt_id(it.get("campaign_id"))
        if ckey:
            c = by_c.setdefault(ckey, {"campaign_id": ckey, "campaign_name": it.get("campaign_name"),
                                      "revenue": 0.0, "profit": 0.0, "conversions": 0})
            c["revenue"] += rev; c["profit"] += pr; c["conversions"] += cv
        pkey = _fmt_id(it.get("publisher_id"))
        if pkey:
            p = by_p.setdefault(pkey, {"publisher_id": pkey, "publisher_name": it.get("publisher_name"),
                                      "revenue": 0.0, "profit": 0.0, "conversions": 0})
            p["revenue"] += rev; p["profit"] += pr; p["conversions"] += cv
    for c in by_c.values():
        c["revenue"] = round(c["revenue"], 2); c["profit"] = round(c["profit"], 2)
    for p in by_p.values():
        p["revenue"] = round(p["revenue"], 2); p["profit"] = round(p["profit"], 2)
    return {
        "total": {k: round(v, 2) for k, v in tot.items()},
        "by_campaign": sorted(by_c.values(), key=lambda x: x["revenue"], reverse=True)[:8],
        "by_publisher": sorted(by_p.values(), key=lambda x: x["revenue"], reverse=True)[:8],
    }


def _build_campaign_change(report, prev_date: str, curr_date: str) -> list[dict]:
    """把 /report（dimensions=date,campaign）按 campaign 汇总，计算 curr_date 相对 prev_date 的
    revenue/profit 环比。返回条目包含完整字段，供 LLM 直接下钻 kpi_compare：
      {campaign_id, campaign_name, revenue(本期), revenue_prev, revenue_change,
       profit(本期), profit_prev, profit_change, 及 *_change_pct}
    """
    items = (report or {}).get("items", []) if isinstance(report, dict) else []
    by_c: dict[str, dict] = {}
    for it in items:
        cid = _fmt_id(it.get("campaign_id"))
        if not cid:
            continue
        d = str(it.get("date", ""))
        if d not in (prev_date, curr_date):
            continue
        c = by_c.setdefault(cid, {
            "campaign_id": cid,
            "campaign_name": it.get("campaign_name", ""),
            "revenue_prev": 0.0, "revenue_curr": 0.0,
            "profit_prev": 0.0, "profit_curr": 0.0,
        })
        rev = _to_float(it.get("revenue"))
        prf = _to_float(it.get("profit"))
        if d == prev_date:
            c["revenue_prev"] += rev
            c["profit_prev"] += prf
        else:
            c["revenue_curr"] += rev
            c["profit_curr"] += prf

    out = []
    for c in by_c.values():
        rv_p, rv_c = c["revenue_prev"], c["revenue_curr"]
        pf_p, pf_c = c["profit_prev"], c["profit_curr"]
        row = {
            "campaign_id": c["campaign_id"],
            "campaign_name": c["campaign_name"],
            "revenue": round(rv_c, 2),
            "revenue_prev": round(rv_p, 2),
            "revenue_change": round(rv_c - rv_p, 2),
            "profit": round(pf_c, 2),
            "profit_prev": round(pf_p, 2),
            "profit_change": round(pf_c - pf_p, 2),
        }
        if rv_p:
            row["revenue_change_pct"] = round((rv_c - rv_p) / rv_p * 100, 2)
        if pf_p:
            row["profit_change_pct"] = round((pf_c - pf_p) / pf_p * 100, 2)
        out.append(row)
    return out


def _resolve_cross_advertiser_ids(connector, token, pkg=None, owner_user_id=None,
                                  owner_role=None, seed_adv_ids=None):
    """交叉维度下，把 包名 / 负责人 归因到广告主集合，并与显式 advertiser_id 取交集。

    返回最终广告主 id 列表（可能为空）。语义：跨维度 = 同时满足（AND）。
      - seed_adv_ids: 直接给定的 advertiser_id 集合（基础集）
      - pkg: 包名 -> /advertiser-publisher-pkg-maps 归因出的归属广告主
      - owner_user_id: 负责人 -> /advertisers?am=|?bd= 名下广告主
    每次叠加一个维度都做交集，确保「owner X 的包 Y」= X 名下 且 推广 Y 的广告主。
    """
    base = set(str(x) for x in (seed_adv_ids or []) if x)
    restricted = bool(base)  # 已有显式 advertiser_id 则后续维度都要与之交集
    if pkg:
        maps, _ = _safe_api_get(connector, "/advertiser-publisher-pkg-maps",
                                params={"packagename": str(pkg), "page": 1, "page_size": 100}, token=token)
        items = (maps or {}).get("items", []) if isinstance(maps, dict) else []
        pkg_adv = {_fmt_id(i.get("advertiser_id")) for i in items if i.get("advertiser_id")}
        base = pkg_adv if not restricted else (base & pkg_adv)
        restricted = True
    if owner_user_id:
        owner_adv = set()
        for r in (["am", "bd"] if owner_role is None else [owner_role]):
            # 分页扫描（API 限制 page_size<=100，单角色最多 5 页 = 500 个广告主）
            for pg in range(1, 6):
                advs, _ = _safe_api_get(connector, "/advertisers",
                                        params={r: str(owner_user_id), "page": pg, "page_size": 100}, token=token)
                its = (advs or {}).get("items", []) if isinstance(advs, dict) else []
                if not its:
                    break
                for it in its:
                    owner_adv.add(_fmt_id(it.get("id")))
                if len(its) < 100:
                    break
        base = owner_adv if not restricted else (base & owner_adv)
        restricted = True
    return sorted(base)


def extract_entity_id(question: str, params: Optional[dict]) -> tuple:
    """向后兼容薄封装：返回 (analysis_type 或 None, params)。

    新代码建议直接用 extract_entities + resolve_entities。此处保留以兼容旧调用方。
    """
    ents = extract_entities(question, params)
    if ents.get("campaign_id"):
        return "campaign_detail", {**params, "campaign_id": ents["campaign_id"]}
    if ents.get("advertiser_id"):
        return "advertiser_deepdive", {**params, "advertiser_id": ents["advertiser_id"]}
    if ents.get("publisher_id"):
        return "publisher_deepdive", {**params, "publisher_id": ents["publisher_id"]}
    return None, params


def fetch_qa_context(connector, token: Optional[str] = None, question: str = "") -> dict:
    """拉取一个紧凑的「全局态势」上下文作为问答 grounding。

    使用调用方透传的 token（按该用户权限取数），与 analytics 同源。
    多个子源独立容错，单个失败只在该源的 errors 里体现。
    """
    today = datetime.now()
    yesterday = (today - timedelta(days=1)).strftime("%Y-%m-%d")
    daily_kpi, e1 = _safe_api_get(
        connector, "/overview/daily-kpi", params={"date": yesterday}, token=token
    )
    ranking, e2 = _safe_api_get(connector, "/overview/ranking", token=token)
    anomaly, e3 = _safe_api_get(connector, "/overview/ranking/anomaly-warning", token=token)
    quality, e4 = _safe_api_get(connector, "/campaign-quality/publisher", token=token)
    return {
        "daily_kpi_yesterday": (daily_kpi or {}).get("items") if isinstance(daily_kpi, dict) else daily_kpi,
        "ranking_top": (ranking if isinstance(ranking, list) else [])[:10],
        "anomaly_warning": (anomaly if isinstance(anomaly, list) else [])[:10],
        "quality_summary": quality,
        "errors": [e for e in (e1, e2, e3, e4) if e],
    }


def _trim_for_prompt(ctx: dict, limit: int = 6000) -> str:
    """把上下文序列化为适合塞进 LLM prompt 的紧凑 JSON 文本（截断保护）。"""
    try:
        text = json.dumps(ctx, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        text = str(ctx)
    if len(text) > limit:
        text = text[:limit] + "\n...（上下文过长已截断）"
    return text


# 各分析类型对应的中文进度标签（SSE progress 事件 label 用）
_STAGE_LABELS: dict = {
    "daily_summary": "每日复盘",
    "scaling_opportunity": "放量机会",
    "finance_check": "财务对账",
    "account_overview": "账户全景",
    "publisher_deepdive": "渠道下钻",
    "scaling_capacity": "放量容量",
    "campaign_detail": "活动详情",
    "advertiser_deepdive": "广告主下钻",
    "traffic_policy_check": "流量策略",
    "kpi_compare": "环比对比",
    "campaign_ranking": "利润下滑排名",
    "pkg_deepdive": "包名下钻",
    "owner_performance": "负责人业绩",
    "cross_dimension": "交叉维度",
    "account_profit_rollup": "全账户利润汇总",
    "am_leaderboard": "AM 排名",
    "advertisers_missing_owner": "缺 AM 广告主",
    "metric_ranking": "点击/转化极端排名",
    "global_context": "全局态势上下文",
}


def process_question(
    question: str,
    connector,
    llm,
    token: Optional[str] = None,
    params: Optional[dict] = None,
    operator_id: str = "anonymous",
    token_mode: str = "system",
    analysis_type: Optional[str] = None,
    history: Optional[str] = None,
    history_entities: Optional[dict] = None,
    on_progress=None,
    on_context_ready=None,
    on_token=None,
) -> dict:
    """端到端执行一次自然语言问答，支持深度下钻。

    上下文选择优先级（①②③ 走深度取数层，④ 走浅层全局兜底）：
      ① 显式 analysis_type（前端胶囊透传）        -> route_source="explicit"
      ② 五维实体抽取（extract_entities+resolve_entities）-> 按命中优先级
         若同时命中 ≥2 个维度 -> cross_dimension（联合过滤，各维度取交集），route_source="entity"
         否则按最高优先级单维下钻：
         campaign_id > advertiser_id > publisher_id > package_name > owner_user_id
         各自下钻到 campaign_detail / advertiser_deepdive / publisher_deepdive /
         pkg_deepdive / owner_performance，route_source="entity"
      ③ 关键词推断 analysis_type（infer_analysis_type）-> 命中则同样走深度上下文，route_source="inferred"
      ④ 三者皆无/不合法                           -> 退回浅层全局上下文 fetch_qa_context（原行为，无 route_source）

    - connector / llm / token：与 analytics 同源（token 决定按谁的数据权限取数）
    - 返回 answer（Markdown），并附 result / data 别名以兼容调用方 .answer/.result/.data 取值
    - context_summary 在走深度上下文时额外回显 analysis_type / route_source（explicit|entity|inferred）/ date_or_month
    - history / history_entities：多轮会话上下文（由 chat_store 提供）。history 为已格式化的历史对话文本，
      注入 LLM 提示以消解「它/这个」指代；history_entities 为上一轮解析出的实体，仅在本轮无任何显式实体时回退沿用。
    """
    # —— 1. 决定用哪套上下文 ——
    route_source = None
    if analysis_type in ANALYSIS_TYPES:
        route_source = "explicit"
    else:
        # ② 五维实体抽取（优先级高于关键词表）：Campaign/Advertiser/Publisher/Package/Owner
        ents = extract_entities(question, params)
        ents = resolve_entities(ents, connector, token)  # 名称/代号 -> 可下钻 id
        # ②.5 裸 ID 反查：运营只输入纯数字 ID（无 adv/pub/camp/广告主/渠道 等前缀）时，
        # 反查它属于 advertiser / publisher / campaign 哪一维并自动归类（ID 空间不重叠，命中唯一，
        # 无需运营确认）。ID 不存在或全部探测失败则保持 None，继续走下方浅层兜底。
        if not any(ents.get(k) for k in ("campaign_id", "advertiser_id", "publisher_id",
                                         "package_name", "owner_user_id")):
            bare = _extract_bare_id(question)
            if bare is not None:
                kind = resolve_bare_id(bare, connector, token)
                if kind == "campaign":
                    ents["campaign_id"] = str(bare)
                elif kind == "advertiser":
                    ents["advertiser_id"] = str(bare)
                elif kind == "publisher":
                    ents["publisher_id"] = str(bare)
        params = params or {}  # 确保后续 {**params, ...} 字典展开安全（process_question 默认 params=None）
        params["question"] = question  # 透传原始问题给下游取数器（如 campaign_ranking 判断「今日/昨天」走日环比）
        # —— 多轮指代消解：本轮完全未显式抽取到任何实体时，回退沿用上一轮解析出的实体 ——
        # 仅「填充」不「覆盖」：若本轮已带实体则以其为准，避免误改写用户显式意图或误触发 cross_dimension。
        if history_entities:
            if not any(ents.get(k) for k in ("campaign_id", "advertiser_id", "publisher_id", "package_name", "owner_user_id")):
                for _k in ("campaign_id", "advertiser_id", "publisher_id", "package_name", "owner_user_id", "owner_role", "owner_name"):
                    if not ents.get(_k) and history_entities.get(_k):
                        ents[_k] = history_entities[_k]
        # 统计命中的维度个数；≥2 个 -> 交叉维度联合下钻（其余单维维持原分支）
        present = []
        if ents.get("campaign_id"):
            present.append("campaign")
        if ents.get("advertiser_id"):
            present.append("advertiser")
        if ents.get("publisher_id"):
            present.append("publisher")
        if ents.get("package_name"):
            present.append("package")
        if ents.get("owner_user_id"):
            present.append("owner")
        ent_type = None
        if len(present) >= 2:
            ent_type = "cross_dimension"
            params = {**params, "campaign_id": ents.get("campaign_id"),
                      "advertiser_id": ents.get("advertiser_id"),
                      "publisher_id": ents.get("publisher_id"),
                      "package_name": ents.get("package_name"),
                      "owner_user_id": ents.get("owner_user_id"),
                      "owner_role": ents.get("owner_role"),
                      "owner_name": ents.get("owner_name"),
                      "cross_dims": present}
        elif ents.get("campaign_id"):
            ent_type, params = "campaign_detail", {**params, "campaign_id": ents["campaign_id"]}
        elif ents.get("advertiser_id"):
            ent_type, params = "advertiser_deepdive", {**params, "advertiser_id": ents["advertiser_id"]}
        elif ents.get("publisher_id"):
            ent_type, params = "publisher_deepdive", {**params, "publisher_id": ents["publisher_id"]}
        elif ents.get("package_name"):
            ent_type, params = "pkg_deepdive", {**params, "package_name": ents["package_name"]}
        elif ents.get("owner_user_id"):
            ent_type, params = "owner_performance", {**params, "owner_user_id": ents["owner_user_id"],
                                                    "owner_role": ents.get("owner_role"),
                                                    "owner_name": ents.get("owner_name")}
        if ent_type:
            # 把抽取到的时间范围并入 params（各深度分析类型透传给数据源）
            if ents.get("date_start"):
                params["date_start"] = ents["date_start"]
            if ents.get("date_end"):
                params["date_end"] = ents["date_end"]
            analysis_type = ent_type
            route_source = "entity"
        else:
            # 无实体时仍把抽取到的时间范围灌入 params（如「本月利润」-> 当月 1 号~今天），
            # 供 account_profit_rollup 等深度类型按日期归集；否则只回退浅层全局上下文。
            if ents.get("date_start"):
                params["date_start"] = ents["date_start"]
            if ents.get("date_end"):
                params["date_end"] = ents["date_end"]
            inferred = infer_analysis_type(question)
            if inferred:
                all_inferred = infer_all_analysis_types(question)
                if len(all_inferred) >= 2:
                    # 复合问题：一句话含多个意图，逐类型取数并合并上下文
                    route_source = "inferred_multi"
                    multi_types = all_inferred
                else:
                    analysis_type = inferred
                    route_source = "inferred"
                    # finance_check 接到「趋势/走势/环比变化」类问题时，默认拉最近 3 个月月度报表，
                    # 避免「本月」数据未出（如当前月刚过半）导致回答全 0。
                    if analysis_type == "finance_check" and any(
                        kw in question for kw in ("趋势", "走势", "环比变化", "变化趋势", "逐月")
                    ):
                        params = params or {}
                        params["trend_months"] = params.get("trend_months") or 3

    if route_source == "inferred_multi":
        # 复合问题：并发取数各子类型 + 整体超时预算 + 单类型超时，避免任一类型慢拖垮整次请求（曾触发 125s 504）。
        per_type_timeout = float(os.getenv("TESS_MULTI_FETCH_TIMEOUT", "45"))
        total_budget = float(os.getenv("TESS_ASK_TOTAL_TIMEOUT", "80"))
        started = time.monotonic()
        total = len(multi_types)
        sections: dict = {}

        def _fetch_one(at):
            return at, fetch_bi_analysis_context(connector, at, token=token, params=params)

        with ThreadPoolExecutor(max_workers=min(total, 6)) as ex:
            futures = {ex.submit(_fetch_one, at): at for at in multi_types}
            for fut in as_completed(futures):
                at = futures[fut]
                idx = multi_types.index(at) + 1
                label = _STAGE_LABELS.get(at, at)
                if time.monotonic() - started > total_budget:
                    sections[at] = None  # 超过整体预算，截断该子目标
                    if on_progress:
                        on_progress(at, f"{label}（超时，数据不足）", idx, total)
                    continue
                try:
                    _, c = fut.result(timeout=per_type_timeout)
                    sections[at] = c
                    if on_progress:
                        on_progress(at, label, idx, total)
                except Exception as e:  # noqa: BLE001 —— 子类型取数失败/超时不应拖垮整轮
                    sections[at] = {
                        "analysis_type": at,
                        "errors": [f"{at} 取数失败/超时: {type(e).__name__}: {e}"],
                    }
                    if on_progress:
                        on_progress(at, f"{label}（失败）", idx, total)
        parts = []
        all_errors = []
        for at in multi_types:  # 保持请求顺序输出
            c = sections.get(at)
            if c is None:
                parts.append(
                    f"【深度下钻：{at}】取数超时（已超过整体预算 {int(total_budget)}s），"
                    "本子目标数据不足，暂无法确认。"
                )
                continue
            if isinstance(c, dict) and c.get("errors"):
                all_errors.extend(c["errors"])
            c = _enrich_names_with_ids(c)
            if at == "advertiser_deepdive":
                c = _advertiser_deepdive_prompt_view(c)
            parts.append(f"【深度下钻：{at}】\n{_trim_for_prompt(c, limit=20000 if at == 'advertiser_deepdive' else 4000)}")
        ctx_text = "\n\n".join(parts)
        ctx = {"errors": all_errors}
        analysis_type = "multi:" + ",".join(multi_types)
        user_prompt = (
            f"【Teensing 业务数据上下文（复合下钻：{analysis_type}）】\n"
            f"{ctx_text}\n\n"
            f"【用户问题】\n{question}\n\n"
            "上方上下文已按【深度下钻：<类型>】分段提供了实际取数结果。"
            "请只基于这些已提供的分段作答，逐段回答每个已取数的子目标；"
            "对于上下文中未提供、或标记为取数失败/超时的子目标，单独用一句话说明"
            "『该子目标当前数据不足，暂无法确认』即可。"
            "严禁自行扩展出用户未问、且上下文也未提供的其它子目标"
            "（例如未请求的 AM 排名、缺 AM 广告主、点击转化极端值、利润汇总等）。"
        )
        summary_extra = {
            "analysis_type": analysis_type,
            "route_source": route_source,
            "multi_types": multi_types,
            "date_or_month": None,
        }
    elif route_source:  # ①②③ 走深度上下文（与 /tess/analytics 同一套取数）
        if on_progress:
            on_progress(analysis_type, _STAGE_LABELS.get(analysis_type, analysis_type), 1, 1)
        # 单类型深度下钻（如 advertiser_deepdive 现需拉 profile+daily-kpi+逐 Campaign 趋势）
        # 同样可能因子数据源慢而拖垮整次请求（曾触发 Cloudflare 100s 504）；
        # 加整体超时预算，超时则降级为「数据不足」而非让整次 HTTP 504。
        fetch_budget = float(os.getenv("TESS_ASK_TOTAL_TIMEOUT", "80"))
        try:
            with ThreadPoolExecutor(max_workers=1) as _fx:
                _fut = _fx.submit(
                    fetch_bi_analysis_context, connector, analysis_type,
                    token=token, params=params,
                )
                ctx = _fut.result(timeout=fetch_budget)
        except Exception as e:  # noqa: BLE001 —— 取数超时/异常降级，不让整次请求 504
            ctx = {
                "analysis_type": analysis_type,
                "errors": [
                    f"{analysis_type} 取数超时/失败（超过整体预算 {int(fetch_budget)}s）："
                    f"{type(e).__name__}: {e}"
                ],
            }
        ctx = _enrich_names_with_ids(ctx)  # 名称追加 (id)，便于核对实体
        # advertiser_deepdive 含逐 Campaign 趋势：改用精简视图（月度趋势优先、日 KPI 压缩），
        # 避免日级明细把截断预算吃光、把真正的月度对比数据裁掉
        if analysis_type == "advertiser_deepdive":
            ctx = _advertiser_deepdive_prompt_view(ctx)
        trim_limit = 20000 if analysis_type == "advertiser_deepdive" else 9000
        ctx_text = _trim_for_prompt(ctx, limit=trim_limit)  # 深度上下文更大，放宽截断
        # 时间范围与长周期对比指导：让用户指定的 7-10 月等被 LLM 明确按月分析
        date_hint = ""
        if ctx.get("date_range"):
            date_hint = f"【分析时间范围】{ctx['date_range']}"
            if ctx.get("long_span"):
                date_hint += ("（跨度较长，请按月对比各 Campaign 的变化趋势与环比，"
                              "指出哪些月份/哪些 Campaign 下滑，并给出下降原因推测与放量机会）"
                              "；趋势数据已按月聚合（每月一个代表点）。")
        user_prompt = (
            f"【Teensing 业务数据上下文（深度下钻：{analysis_type}）】\n"
            f"{ctx_text}\n\n"
            f"【用户问题】\n{question}\n\n"
            f"{date_hint}\n\n"
            "请结合上方深度数据作答；若数据不足以回答，明确告知「数据不足，暂无法确认」，不要臆测。"
        )
        summary_extra = {
            "analysis_type": analysis_type,
            "route_source": route_source,
            "date_or_month": (ctx.get("date") or ctx.get("report_month")
                             or ctx.get("time_range") or ctx.get("date_range")),
        }
    else:  # ③ 浅层全局兜底（保持原行为）
        if on_progress:
            on_progress("global_context", _STAGE_LABELS.get("global_context", "全局态势上下文"), 1, 1)
        ctx = fetch_qa_context(connector, token=token, question=question)
        ctx = _enrich_names_with_ids(ctx)  # 名称追加 (id)，便于核对实体
        ctx_text = _trim_for_prompt(ctx, limit=6000)
        user_prompt = (
            "【Teensing 业务数据上下文】\n"
            f"{ctx_text}\n\n"
            f"【用户问题】\n{question}\n\n"
            "请基于上方上下文作答；若上下文无法支撑，明确告知数据不足。"
        )
        summary_extra = {}

    # —— 多轮上下文注入：帮助 LLM 理解「它 / 这个 / 昨天那个」等指代 ——
    if history:
        user_prompt = (
            "【历史对话（多轮上下文，仅用于理解指代，不要当作本次问题本身）】\n"
            f"{history}\n\n"
        ) + user_prompt

    if on_context_ready:
        on_context_ready()

    # LLM 生成：若提供 on_token 且客户端支持流式（有 stream 方法），则逐块吐字；
    # 否则回退普通 complete。流式过程任意异常都回退 complete，保证总能产出答案。
    _llm_busy_msg = "当前 AI 回答生成服务（DeepSeek）暂时不可用（503/服务繁忙），请稍后重试。"
    if on_token and hasattr(llm, "stream"):
        _chunks: list = []
        try:
            for _tok in llm.stream(ASK_SYSTEM_PROMPT, user_prompt):
                _chunks.append(_tok)
                on_token(_tok)
            answer = "".join(_chunks)
        except LLMUnavailableError:
            answer = _llm_busy_msg
        except Exception:  # noqa: BLE001
            try:
                answer = llm.complete(ASK_SYSTEM_PROMPT, user_prompt, json_mode=False)
            except LLMUnavailableError:
                answer = _llm_busy_msg
    else:
        try:
            answer = llm.complete(ASK_SYSTEM_PROMPT, user_prompt, json_mode=False)
        except LLMUnavailableError:
            answer = _llm_busy_msg
    # 数据依据（provenance）：仅 MysqlDataConnector 具备，API 兜底连接器无此方法则跳过
    provenance = None
    _bp = getattr(connector, "build_provenance", None)
    if callable(_bp):
        provenance = _bp(
            params=params,
            route_source=route_source,
            date_or_month=summary_extra.get("date_or_month"),
        )
    context_summary = {
        "endpoint": "/tess/ask",
        "errors": ctx.get("errors", []),
        "operator_id": operator_id,
        "token_mode": token_mode,
        "llm_usage": llm_last_usage(llm),  # 本次 LLM 调用用量（计费/成本分析）
        "provenance": provenance,
        **summary_extra,
    }
    return {
        "answer": answer,
        "result": answer,  # 兼容调用方 .answer/.result/.data 取值
        "data": answer,
        "context_summary": context_summary,
    }
