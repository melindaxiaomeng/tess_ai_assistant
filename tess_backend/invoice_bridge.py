"""发票平台桥接 —— 运营在业务平台（saas_new）一站式认领开票申请。

链路（spec: dash.midnight-walk.com/specs/003-business-platform-one-stop.md）：
  saas_new 前端 /finance/invoice
    →（nginx 现有 /tess/ 通道，注入 X-API-Key，零 nginx 改动）
    → 本模块 4 条路由（校验 X-Teensing-Token 为真实登录态）
    →（服务端加签：X-Api-Key + X-Timestamp + X-Signature，HMAC-SHA256）
    → 发票平台 finance.melo.support /api/integrations/*

路由（app.py: include_router(invoice_bridge_router, prefix="/tess")）：
  GET  /tess/invoice-bridge/pending-claims            待认领列表
  GET  /tess/invoice-bridge/claim-options             认领弹窗四组下拉
  POST /tess/invoice-bridge/pending-claims/{id}/claim 认领
  POST /tess/invoice-bridge/invoices                  业务平台推送开票申请
  GET  /tess/invoice-bridge/submissions/{external_id}  单子进度查询
  GET  /tess/invoice-bridge/sso-ticket                签发免登 iframe 票据（开票页免登）
  POST /tess/invoice-bridge/approval-callback          接收发票平台审核结果回调（验签）

环境变量：
  INVOICE_PLATFORM_BASE_URL   发票平台地址（默认 https://finance.melo.support）
  INTEGRATION_API_KEY         双方约定 key（与发票平台 .env 一致）
  INTEGRATION_WEBHOOK_SECRET  双方共用签名密钥（与发票平台 .env 一致）
  INVOICE_BRIDGE_TIMEOUT      转发超时秒（默认 20）

安全边界：密钥只存在于本服务环境变量；前端只带自己的登录 token。
签名用请求体原始字节（POST），GET 用空体签名，与发票平台
verify_integration_request 完全一致（±300s 防重放）。
"""

import base64
import calendar
import hashlib
import hmac
import json
import logging
import os
import re
import smtplib
import time
import urllib.parse
import urllib.request
import urllib.error
from email.message import EmailMessage
from email.utils import formataddr
from typing import List, Optional

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .data_connector import get_platform_base_url

logger = logging.getLogger(__name__)
router = APIRouter()

_BASE_URL = os.getenv("INVOICE_PLATFORM_BASE_URL", "https://finance.melo.support").rstrip("/")
_API_KEY = os.getenv("INTEGRATION_API_KEY", "")
_SECRET = os.getenv("INTEGRATION_WEBHOOK_SECRET", "")
_TIMEOUT = int(os.getenv("INVOICE_BRIDGE_TIMEOUT", "20"))

# 发票平台认领请求体（与 integrations.py ClaimSubmissionRequest 对齐）
SERVICE_LINE_DEFAULT = "Advertising Information Technology Services"


class BridgeLineItem(BaseModel):
    business_month: str = Field(..., pattern=r"^\d{4}-\d{2}$")
    description: str = ""
    amount: float


class ClaimBody(BaseModel):
    client_id: int
    company_entity_id: int
    payment_account_id: int
    business_group_id: int
    issue_date: Optional[str] = None        # YYYY-MM-DD
    due_date: Optional[str] = None          # YYYY-MM-DD
    service_line: Optional[str] = None
    beneficiary_info: Optional[str] = None
    other_details: Optional[str] = None


class PushLineItem(BaseModel):
    business_month: str = Field(..., pattern=r"^\d{4}-\d{2}$")
    description: str = ""
    amount: float


class PushBody(BaseModel):
    """业务平台推送开票申请（与发票平台 InboundInvoiceApplication 对齐）。"""
    external_id: str = Field(..., max_length=100)
    idempotency_key: Optional[str] = Field(None, max_length=100)
    client_name: Optional[str] = Field(None, max_length=200)
    invoice_title: Optional[str] = Field(None, max_length=200)
    currency: str = Field("USD", max_length=3)
    total_amount: float
    line_items: List[PushLineItem] = Field(default_factory=list)
    business_month: Optional[str] = Field(None, max_length=20)
    submitter_name: Optional[str] = Field(None, max_length=100)
    submitter_email: Optional[str] = Field(None, max_length=255)
    note: Optional[str] = None


def _require_config():
    if not _API_KEY or not _SECRET:
        raise HTTPException(
            status_code=503,
            detail="Invoice bridge is not configured (INTEGRATION_API_KEY / INTEGRATION_WEBHOOK_SECRET missing)",
        )


def _operator(request: Request, platform_id: Optional[str]) -> dict:
    """校验 X-Teensing-Token 为真实登录态，返回 SaaS 用户信息；无效 401。

    校验方式：用该 token 直接 HTTP 调对应租户 SaaS 后端 GET /users/me
    （base_url 与 Tess 取数同源解析：tess_platforms.base_url →
    TESS_DATA_API_BASE_URL）。⚠️ 不能走 get_data_connector().api_get：
    MySQL 直连类平台（如 Melodong）的 api_get 未实现 /users/me 会抛
    NotImplementedError。发票平台认领是写操作，必须验登录，不做系统 token 回退。
    """
    token = (
        request.headers.get("X-Teensing-Token", "")
        or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    )
    if not token:
        raise HTTPException(status_code=401, detail="Missing operator token (X-Teensing-Token)")
    base_url = get_platform_base_url(platform_id or None).rstrip("/")
    if not base_url:
        raise HTTPException(status_code=503, detail="SaaS backend base_url not configured for this platform")
    req = urllib.request.Request(
        base_url + "/users/me",
        headers={"Authorization": f"Bearer {token}", "User-Agent": "saas-invoice-bridge/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            me = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:200]
        raise HTTPException(status_code=401, detail=f"Operator token rejected by SaaS backend ({e.code}): {detail}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Operator token validation failed: {e}")
    # 解 ApiResponse 外壳：{code,message,data:{...}} / 直接用户对象都兼容
    user = me.get("data") if isinstance(me, dict) and isinstance(me.get("data"), dict) else me
    if not isinstance(user, dict) or not (user.get("id") or user.get("username") or user.get("name")):
        raise HTTPException(status_code=401, detail="Operator token rejected by SaaS backend")
    return user


def _operator_name(user: dict) -> str:
    return (
        user.get("real_name")
        or user.get("username")
        or user.get("name")
        or str(user.get("id") or "")
    )


def _signed_request(method: str, path: str, body: Optional[dict], operator_name: str = "", params: Optional[dict] = None) -> dict:
    """带 API-Key + HMAC 签名请求发票平台并返回解析后的 JSON。

    签名 = HMAC-SHA256(secret, "{timestamp}.{raw_body}") 十六进制小写；
    GET 用空体签名。4xx/5xx 透传发票平台的 code 与 detail 文案。
    params 为 query 参数（仅 GET 列表用）。
    """
    if params:
        path = path + "?" + urllib.parse.urlencode(params)
    raw = b""
    if body is not None:
        raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ts = str(int(time.time()))
    sig = hmac.new(_SECRET.encode("utf-8"), ts.encode("utf-8") + b"." + raw, hashlib.sha256).hexdigest()
    headers = {
        "X-Api-Key": _API_KEY,
        "X-Timestamp": ts,
        "X-Signature": sig,
        "Content-Type": "application/json",
        "User-Agent": "saas-invoice-bridge/1.0",
    }
    if operator_name:
        headers["X-Operator-Name"] = operator_name
    req = urllib.request.Request(
        _BASE_URL + path,
        data=(raw if method == "POST" else None),
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        msg = detail
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict) and parsed.get("detail"):
                msg = parsed["detail"]
        except json.JSONDecodeError:
            pass
        raise HTTPException(status_code=e.code, detail=msg)
    except urllib.error.URLError as e:
        raise HTTPException(status_code=502, detail=f"Invoice platform unreachable: {e.reason}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="Invoice platform returned non-JSON response")


def _signed_request_bytes(method: str, path: str, operator_name: str = "", params: Optional[dict] = None) -> tuple:
    """带 API-Key + HMAC 签名请求发票平台，返回 (status_code, content_bytes, headers)，用于 PDF 二进制透传。

    签名规则与 _signed_request 完全一致（GET 用空体签名）；4xx/5xx 同样透传 detail 文案。
    """
    if params:
        path = path + "?" + urllib.parse.urlencode(params)
    ts = str(int(time.time()))
    sig = hmac.new(_SECRET.encode("utf-8"), ts.encode("utf-8") + b".", hashlib.sha256).hexdigest()
    headers = {
        "X-Api-Key": _API_KEY,
        "X-Timestamp": ts,
        "X-Signature": sig,
        "User-Agent": "saas-invoice-bridge/1.0",
    }
    if operator_name:
        headers["X-Operator-Name"] = operator_name
    req = urllib.request.Request(_BASE_URL + path, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:500]
        msg = detail
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict) and parsed.get("detail"):
                msg = parsed["detail"]
        except json.JSONDecodeError:
            pass
        raise HTTPException(status_code=e.code, detail=msg)
    except urllib.error.URLError as e:
        raise HTTPException(status_code=502, detail=f"Invoice platform unreachable: {e.reason}")


@router.get("/invoice-bridge/pending-claims")
def bridge_pending_claims(
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """待认领列表（运营登录态校验 → 转发发票平台）。"""
    _require_config()
    _operator(request, x_platform_id or None)
    return _signed_request("GET", "/api/integrations/pending-claims", None)


@router.get("/invoice-bridge/claim-options")
def bridge_claim_options(
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """认领弹窗四组下拉：clients / business_groups / company_entities / payment_accounts。"""
    _require_config()
    _operator(request, x_platform_id or None)
    return _signed_request("GET", "/api/integrations/claim-options", None)


@router.post("/invoice-bridge/pending-claims/{sub_id}/claim")
def bridge_claim(
    sub_id: int,
    body: ClaimBody,
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """认领：转成正式待审发票。X-Operator-Name 带真实运营名供发票平台审计。"""
    _require_config()
    user = _operator(request, x_platform_id or None)
    payload = body.model_dump(exclude_none=True)
    return _signed_request(
        "POST",
        f"/api/integrations/pending-claims/{sub_id}/claim",
        payload,
        operator_name=_operator_name(user),
    )


@router.post("/invoice-bridge/invoices")
def bridge_push_invoice(
    body: PushBody,
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """业务平台推送开票申请 → 发票平台落库为 PENDING_CLAIM。

    幂等：发票平台按 external_id / idempotency_key 去重，重复推返回已有单子。
    line_items 为空且带 business_month 时，发票平台自动生成单行明细。
    """
    _require_config()
    user = _operator(request, x_platform_id or None)
    payload = body.model_dump(exclude_none=True)
    return _signed_request(
        "POST",
        "/api/integrations/invoices",
        payload,
        operator_name=_operator_name(user),
    )


@router.get("/invoice-bridge/submissions")
def bridge_submissions(
    request: Request,
    status: str = "",
    external_id: str = "",
    limit: int = 100,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """已处理单子列表（Processed Tab）：status 逗号分隔过滤，external_id 模糊搜索。"""
    _require_config()
    _operator(request, x_platform_id or None)
    params = {}
    if status:
        params["status"] = status
    if external_id:
        params["external_id"] = external_id
    if limit and limit != 100:
        params["limit"] = limit
    if x_platform_id:
        params["platform"] = x_platform_id.strip().lower()
    return _signed_request("GET", "/api/integrations/submissions", None, params=params)


@router.get("/invoice-bridge/submissions/{external_id}")
def bridge_submission(
    external_id: str,
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """单子进度查询：status / invoice_number / rejected_reason / webhooks 投递记录。"""
    _require_config()
    _operator(request, x_platform_id or None)
    params = {"platform": x_platform_id.strip().lower()} if x_platform_id else None
    return _signed_request("GET", f"/api/integrations/invoices/{external_id}", None, params=params)


@router.get("/invoice-bridge/submissions/{external_id}/pdf")
def bridge_submission_pdf(
    external_id: str,
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """下载已审批发票的 PDF（验登录态 → 签名转发发票平台二进制流）。

    发票平台 /api/integrations/invoices/{external_id}/pdf 要求 APPROVED 才放行，
    未审批/未生成发票会返回 403/404，这里原样透传状态码与 detail。
    """
    _require_config()
    _operator(request, x_platform_id or None)
    params = {"platform": x_platform_id.strip().lower()} if x_platform_id else None
    _status, content, resp_headers = _signed_request_bytes(
        "GET", f"/api/integrations/invoices/{external_id}/pdf", params=params
    )
    out_headers = {}
    cd = resp_headers.get("Content-Disposition") or resp_headers.get("content-disposition")
    if cd:
        out_headers["Content-Disposition"] = cd
    return Response(content=content, media_type="application/pdf", headers=out_headers)


@router.get("/invoice-bridge/ledger")
def bridge_invoice_ledger(
    request: Request,
    status: str = "",
    approval_status: str = "",
    search: str = "",
    date_from: str = "",
    date_to: str = "",
    business_month_from: str = "",
    business_month_to: str = "",
    page: int = 1,
    page_size: int = 10,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """正式发票台账（发票平台 InvoicesView 同源数据）：验登录态 → 签名转发，按平台业务组隔离。

    Records 只显示当前登录人创建的发票：按登录人 email 匹配 created_by_user.email。
    """
    _require_config()
    user = _operator(request, x_platform_id or None)
    params = {
        "status": status,
        "approval_status": approval_status,
        "search": search,
        "date_from": date_from,
        "date_to": date_to,
        "business_month_from": business_month_from,
        "business_month_to": business_month_to,
        "page": page,
        "page_size": page_size,
    }
    if x_platform_id:
        params["platform"] = x_platform_id.strip().lower()
    email = str(user.get("email") or "").strip().lower()
    if email:
        params["created_by_email"] = email
    return _signed_request("GET", "/api/integrations/ledger", None, params=params)


@router.get("/invoice-bridge/ledger/{invoice_id}/pdf")
def bridge_invoice_ledger_pdf(
    invoice_id: int,
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """下载正式发票台账中的 PDF（按发票 id）：验登录态 → 签名转发二进制流，按平台业务组隔离。"""
    _require_config()
    _operator(request, x_platform_id or None)
    params = {"platform": x_platform_id.strip().lower()} if x_platform_id else None
    _status, content, resp_headers = _signed_request_bytes(
        "GET", f"/api/integrations/ledger/{invoice_id}/pdf", params=params
    )
    out_headers = {}
    cd = resp_headers.get("Content-Disposition") or resp_headers.get("content-disposition")
    if cd:
        out_headers["Content-Disposition"] = cd
    return Response(content=content, media_type="application/pdf", headers=out_headers)


def _build_sso_ticket(operator: str, external_id: str, email: str = "", platform: str = "") -> tuple[int, str]:
    """签发免登 iframe 票据，算法与发票平台 app/utils/sso_ticket.py 完全一致。

    payload_b64 = base64url(json({ts, nonce, operator, email, platform, external_id})).rstrip("=")
    sig         = hex(HMAC_SHA256(secret, f"{ts}.{payload_b64}"))
    ticket      = f"{payload_b64}.{sig}"
    票据有效期 ±300s，每次打开 iframe 现签，不缓存复用。
    email    用于发票平台按邮箱匹配已有 member 账号，让创建人显示真实操作人。
    platform 用于发票平台按平台预选业务组并做记录隔离（melodong/seanear/wldoncpi/ioger）。
    """
    ts = int(time.time())
    platform = (platform or "").strip().lower()
    nonce = hashlib.sha1(f"{ts}:{operator}:{email}:{platform}:{external_id}".encode("utf-8")).hexdigest()[:16]
    payload = {
        "ts": ts,
        "nonce": nonce,
        "operator": operator or "",
        "email": email or "",
        "platform": platform,
        "external_id": external_id or "",
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_SECRET.encode("utf-8"), f"{ts}.{payload_b64}".encode("utf-8"), hashlib.sha256).hexdigest()
    return ts, f"{payload_b64}.{sig}"


@router.get("/invoice-bridge/sso-ticket")
def bridge_sso_ticket(
    request: Request,
    external_id: str = "",
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """签发免登 iframe 票据，返回发票平台 /sso 地址供 saas_new 内嵌开票页。

    验登录态 → 用 INTEGRATION_WEBHOOK_SECRET 签短时票据 → 拼 /sso?ticket=...&external_id=...。
    密钥只在本服务 env；前端只带自己的登录 token，按返回的 sso_url 加载 iframe。
    """
    _require_config()
    user = _operator(request, x_platform_id or None)
    operator = _operator_name(user)
    email = str(user.get("email") or "").strip().lower()
    platform = (x_platform_id or "").strip().lower()
    ts, ticket = _build_sso_ticket(operator, external_id, email, platform)
    query = urllib.parse.urlencode({"ticket": ticket, "external_id": external_id, "platform": platform})
    return {
        "sso_url": f"{_BASE_URL}/sso?{query}",
        "external_id": external_id,
        "operator": operator,
        "email": email,
        "platform": platform,
        "ts": ts,
        "expires_in": 300,
    }


# ==================== R2 邮件：读 Finance - Settings 配置 + 发信 ====================
# 三样配置（收件人 / 发件人 SMTP / 邮件模板）都在业务平台 Finance - Settings 内维护，
# 对应 adminv3 后端 /api/v1/{recipient-emails,sender-emails,email-templates}。
# 桥接层用运营自己的 X-Teensing-Token 调本平台业务后端读取，天然按平台隔离；
# SMTP 密码只在服务端内存里过一遍，绝不落前端、不落日志。
# 发送记录落 /data 持久卷 JSONL（容器重建不丢），供 Records 页展示「已发送」。

MAIL_LOG_PATH = os.getenv("INVOICE_MAIL_LOG_PATH", "/data/invoice_email_sends.jsonl")


def _operator_token(request: Request) -> str:
    return (
        request.headers.get("X-Teensing-Token", "")
        or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    )


def _saas_get(token: str, platform_id: Optional[str], path: str):
    """用运营 token 调业务平台后端 GET /api/v1{path}，解 ApiResponse 外壳。"""
    base_url = get_platform_base_url(platform_id or None).rstrip("/")
    if not base_url:
        raise HTTPException(status_code=503, detail="SaaS backend base_url not configured for this platform")
    req = urllib.request.Request(
        base_url + path,
        headers={"Authorization": f"Bearer {token}", "User-Agent": "saas-invoice-bridge/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise HTTPException(status_code=e.code, detail=f"SaaS config API {path} failed ({e.code}): {detail}")
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        raise HTTPException(status_code=502, detail=f"SaaS config API {path} unreachable: {e}")
    # {code:0, message, data} 外壳
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def _read_mail_sends(platform: str, external_id: str = "", invoice_id: str = "") -> list:
    if not os.path.exists(MAIL_LOG_PATH):
        return []
    rows = []
    with open(MAIL_LOG_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if platform and (r.get("platform") or "").lower() != platform.lower():
                continue
            if external_id and r.get("external_id") != external_id:
                continue
            if invoice_id and str(r.get("invoice_id") or "") != str(invoice_id):
                continue
            rows.append(r)
    rows.reverse()  # 最新在前
    return rows


def _append_mail_send(rec: dict) -> None:
    os.makedirs(os.path.dirname(MAIL_LOG_PATH) or ".", exist_ok=True)
    with open(MAIL_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


class SendInvoiceEmailBody(BaseModel):
    invoice_id: int
    external_id: Optional[str] = Field(None, max_length=100)
    invoice_number: Optional[str] = Field(None, max_length=50)
    client_name: Optional[str] = Field(None, max_length=200)
    total_amount: Optional[float] = None
    currency: Optional[str] = Field(None, max_length=3)
    sender_id: int
    recipient_ids: List[int] = Field(..., min_length=1)
    template_id: int
    subject: Optional[str] = Field(None, max_length=255)


def _parse_business_months(line_items: list) -> list[tuple[int, int]]:
    """从明细行 business_month（YYYY-MM）解析出排序去重后的 (year, month) 列表。"""
    months = []
    for item in line_items or []:
        raw = str((item or {}).get("business_month") or "").strip()
        m = re.match(r"^(\d{4})-(\d{2})$", raw)
        if not m:
            continue
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            months.append((year, month))
    return sorted(set(months))


def _service_period_from_line_items(line_items: list) -> tuple[str, str]:
    """从明细行的 business_month（YYYY-MM）推算服务起止日。

    单月 2026-12 -> 2026-12-01, 2026-12-31；
    跨多月取最早月月初到最晚月月末。无法解析时返回空串。
    """
    months = _parse_business_months(line_items)
    if not months:
        return "", ""
    y0, m0 = months[0]
    y1, m1 = months[-1]
    return f"{y0:04d}-{m0:02d}-01", f"{y1:04d}-{m1:02d}-{calendar.monthrange(y1, m1)[1]:02d}"


def _service_period_labels(line_items: list) -> tuple[str, str]:
    """按月份展示服务周期，返回 (英文月份名, 数字 YYYY-MM)。

    单月 2026-12 -> ('December 2026', '2026-12')
    跨月同年 2026-10/2026-11 -> ('October – November 2026', '2026-10 – 2026-11')
    跨年 2026-12/2027-01 -> ('December 2026 – January 2027', '2026-12 – 2027-01')
    """
    months = _parse_business_months(line_items)
    if not months:
        return "", ""
    y0, m0 = months[0]
    y1, m1 = months[-1]
    num0, num1 = f"{y0:04d}-{m0:02d}", f"{y1:04d}-{m1:02d}"
    if (y0, m0) == (y1, m1):
        return f"{calendar.month_name[m0]} {y0}", num0
    if y0 == y1:
        return f"{calendar.month_name[m0]} – {calendar.month_name[m1]} {y1}", f"{num0} – {num1}"
    return f"{calendar.month_name[m0]} {y0} – {calendar.month_name[m1]} {y1}", f"{num0} – {num1}"


def _render_email_body(content: str, ctx: dict) -> str:
    """轻量占位符替换：兼容 [!#key] / $[!#key] / {{key}} 三种写法，未知占位符原样保留。"""
    if not content:
        return ""
    out = content
    for key, val in ctx.items():
        s = "" if val is None else str(val)
        out = out.replace(f"[!#{key}]", s)
        out = out.replace(f"{{{{{key}}}}}", s)
    return out


def _build_invoice_email_content(template: dict, inv_data: dict, body) -> tuple[dict, str, str]:
    """Build template context, rendered HTML body and subject shared by preview & send.

    R3: when the invoice is a void-and-reissue replacement (replaces_invoice_number set),
    prefix the subject and prepend a prominent notice to the body stating
    "以此为准" and the original invoice number it replaces.
    """
    client = inv_data.get("client") or {}
    replaces = (inv_data.get("replaces_invoice_number") or "").strip()
    start_date, end_date = _service_period_from_line_items(inv_data.get("line_items") or [])
    service_period, service_month = _service_period_labels(inv_data.get("line_items") or [])
    ctx = {
        "external_id": inv_data.get("external_id") or body.external_id or "",
        "invoice_number": inv_data.get("invoice_number") or body.invoice_number or "",
        "client_name": body.client_name or client.get("short_name") or client.get("full_name") or "",
        "total_amount": inv_data.get("total_amount") if inv_data.get("total_amount") is not None else (body.total_amount or ""),
        "currency": inv_data.get("currency") or body.currency or "",
        "date": time.strftime("%Y-%m-%d"),
        "replaces_invoice_number": replaces,
        "start_date": start_date,
        "end_date": end_date,
        "service_period": service_period,
        "service_month": service_month,
        "due_date": inv_data.get("due_date") or "",
    }
    html = _render_email_body(template.get("content") or "", ctx)
    raw_subject = (body.subject or "").strip() or (template.get("subject") or "").strip() or f"Invoice {ctx['invoice_number']}"
    subject = _render_email_body(raw_subject, ctx)
    if replaces:
        notice = (
            '<div style="margin:0 0 16px;padding:12px 16px;background:#fff7e6;'
            'border:1px solid #ffd591;border-left:4px solid #fa8c16;border-radius:4px;'
            'color:#d46b08;font-size:14px;line-height:1.6;">'
            f'<strong>以此为准：</strong>本发票（{ctx["invoice_number"]}）为重新开具发票，'
            f'替代原发票号 <strong>{replaces}</strong>，原发票已作废。'
            '</div>'
        )
        html = notice + (html or "")
        if "以此为准" not in subject:
            subject = f"【以此为准】{subject}"
    return ctx, html, subject


@router.get("/invoice-bridge/mail-options")
def bridge_mail_options(
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """Finance - Settings 三组配置下拉：senders / recipients / templates。"""
    token = _operator_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Missing operator token (X-Teensing-Token)")
    _operator(request, x_platform_id or None)
    platform = x_platform_id or None
    return {
        "senders": _saas_get(token, platform, "/sender-emails/options"),
        "recipients": _saas_get(token, platform, "/recipient-emails/options"),
        "templates": _saas_get(token, platform, "/email-templates/options"),
    }


@router.get("/invoice-bridge/mail-sends")
def bridge_mail_sends(
    request: Request,
    external_id: str = "",
    invoice_id: str = "",
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """已发送邮件记录（按平台隔离，可按 external_id / invoice_id 过滤），供台账展示已发送标记。"""
    _operator(request, x_platform_id or None)
    return {"items": _read_mail_sends((x_platform_id or "").strip().lower(), external_id.strip(), invoice_id.strip())}


@router.get("/invoice-bridge/pending-send-notices")
def bridge_pending_send_notices(
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """待发送发票通知（站内红点 + 通知中心），归属「业务平台提交人」。

    归属口径：用当前登录人 email 匹配发票台账 created_by_user.email —— 即开票时
    SSO 按提交人 email 匹配到的发票平台成员（匹配不到则回退 bp_operator，不会串人）。
    待发送条件：APPROVED + ACTIVE + 尚无邮件发送记录，
    且开票日期晚于 2026-12-23（仅提醒新流程发票；含直接在发票系统开具、无 external_id 的票）。
    动态计算：审批通过即出现、发邮件后自动消失，无需额外通知表或状态维护。
    """
    NOTICE_ISSUE_DATE_AFTER = "2026-12-23"
    _require_config()
    user = _operator(request, x_platform_id or None)
    email = str(user.get("email") or "").strip().lower()
    platform = (x_platform_id or "").strip().lower()
    params = {
        "platform": platform,
        "approval_status": "APPROVED",
        "status": "ACTIVE",
        "page": 1,
        "page_size": 100,
    }
    items = []
    page = 1
    while True:
        params["page"] = page
        data = _signed_request("GET", "/api/integrations/ledger", None, params=params)
        if isinstance(data, dict) and isinstance(data.get("data"), dict):
            data = data["data"]
        batch = (data.get("items") or []) if isinstance(data, dict) else []
        items.extend(batch)
        if not batch or page >= (data.get("total_pages") or 1):
            break
        page += 1

    # 已发邮件的发票集合（invoice_id / external_id 双匹配，防前端传参差异）
    sends = _read_mail_sends(platform)
    sent_inv = {str(s.get("invoice_id")) for s in sends if s.get("invoice_id") is not None}
    sent_ext = {str(s.get("external_id") or "") for s in sends if s.get("external_id")}

    notices = []
    for inv in items:
        issue_date = str(inv.get("issue_date") or "").strip()
        if not issue_date or issue_date <= NOTICE_ISSUE_DATE_AFTER:
            continue
        ext = str(inv.get("external_id") or "").strip()
        cb = inv.get("created_by_user") or {}
        cb_email = str(cb.get("email") or "").strip().lower()
        if not email or cb_email != email:
            continue
        if str(inv.get("id")) in sent_inv or (ext and ext in sent_ext):
            continue
        notices.append({
            "invoice_id": inv.get("id"),
            "external_id": ext,
            "invoice_number": inv.get("invoice_number"),
            "client_name": inv.get("client_full_name") or inv.get("client_short_name") or "",
            "total_amount": inv.get("total_amount"),
            "currency": inv.get("currency"),
            "issue_date": inv.get("issue_date"),
            "replaces_invoice_number": inv.get("replaces_invoice_number"),
        })
    return {"count": len(notices), "items": notices}


@router.post("/invoice-bridge/preview-invoice-email")
def bridge_preview_invoice_email(
    body: SendInvoiceEmailBody,
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """只读预览：按发信同一套逻辑渲染主题/正文/收件人/附件名，不真发、不写发送记录。"""
    _require_config()
    token = _operator_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Missing operator token (X-Teensing-Token)")
    _operator(request, x_platform_id or None)
    platform = (x_platform_id or "").strip().lower()

    # 收件人 / 发件人 / 模板明细（与发信一致）
    recipients_raw = _saas_get(token, platform, "/recipient-emails")
    rec_items = recipients_raw.get("items", []) if isinstance(recipients_raw, dict) else (recipients_raw or [])
    rec_by_id = {int(r["id"]): r for r in rec_items if r.get("id") is not None}
    to_addrs = []
    for rid in body.recipient_ids:
        r = rec_by_id.get(rid)
        if not r:
            r = _saas_get(token, platform, f"/recipient-emails/{rid}")
        addr = (r.get("email_address") or "").strip()
        if addr and addr not in to_addrs:
            to_addrs.append(addr)
    if not to_addrs:
        raise HTTPException(status_code=400, detail="No valid recipient email addresses")

    sender = _saas_get(token, platform, f"/sender-emails/{body.sender_id}")
    template = _saas_get(token, platform, f"/email-templates/{body.template_id}")
    from_addr = (sender.get("email_address") or sender.get("auth_username") or "").strip()
    from_name = (sender.get("email_name") or "").strip()
    if not from_addr:
        raise HTTPException(status_code=400, detail="Sender email config incomplete")

    # PDF 文件名与模板变量（与发信一致，仅只读）
    params = {"platform": platform} if platform else None
    _status, _pdf_bytes, resp_headers = _signed_request_bytes(
        "GET", f"/api/integrations/ledger/{body.invoice_id}/pdf", params=params
    )
    cd = resp_headers.get("Content-Disposition") or resp_headers.get("content-disposition") or ""
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.I)
    pdf_name = urllib.parse.unquote(m.group(1)) if m else f"{body.invoice_number or body.invoice_id}.pdf"

    inv = _signed_request("GET", f"/api/integrations/ledger/{body.invoice_id}", None, params=params)
    inv_data = inv.get("data", inv) if isinstance(inv, dict) else {}
    ctx, html, subject = _build_invoice_email_content(template, inv_data, body)
    return {
        "from": formataddr((from_name, from_addr)) if from_name else from_addr,
        "to": to_addrs,
        "subject": subject,
        "html": html,
        "attachment": pdf_name,
        "replaces_invoice_number": ctx["replaces_invoice_number"],
    }


@router.post("/invoice-bridge/send-invoice-email")
def bridge_send_invoice_email(
    body: SendInvoiceEmailBody,
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """取 Finance - Settings 三样配置 + 下载发票 PDF + SMTP 发信 + 记发送记录。"""
    _require_config()
    token = _operator_token(request)
    if not token:
        raise HTTPException(status_code=401, detail="Missing operator token (X-Teensing-Token)")
    user = _operator(request, x_platform_id or None)
    platform = (x_platform_id or "").strip().lower()

    # 1) 收件人 / 发件人 / 模板明细（业务平台本平台库，运营 token 鉴权）
    recipients_raw = _saas_get(token, platform, "/recipient-emails")
    rec_items = recipients_raw.get("items", []) if isinstance(recipients_raw, dict) else (recipients_raw or [])
    rec_by_id = {int(r["id"]): r for r in rec_items if r.get("id") is not None}
    to_addrs = []
    for rid in body.recipient_ids:
        r = rec_by_id.get(rid)
        if not r:
            # 兜底按 single 详情查
            r = _saas_get(token, platform, f"/recipient-emails/{rid}")
        addr = (r.get("email_address") or "").strip()
        if addr and addr not in to_addrs:
            to_addrs.append(addr)
    if not to_addrs:
        raise HTTPException(status_code=400, detail="No valid recipient email addresses")

    sender = _saas_get(token, platform, f"/sender-emails/{body.sender_id}")
    template = _saas_get(token, platform, f"/email-templates/{body.template_id}")
    smtp_host = (sender.get("smtp_host") or "").strip()
    smtp_port = int(sender.get("smtp_port") or 465)
    smtp_user = (sender.get("auth_username") or "").strip()
    smtp_pass = (sender.get("auth_password") or "").strip()
    from_addr = (sender.get("email_address") or smtp_user).strip()
    from_name = (sender.get("email_name") or "").strip()
    if not (smtp_host and smtp_user and smtp_pass and from_addr):
        raise HTTPException(status_code=400, detail="Sender SMTP config incomplete")

    # 2) 下载发票 PDF（按正式发票 id，仅 APPROVED 可下，按平台业务组隔离，签名转发）
    params = {"platform": platform} if platform else None
    _status, pdf_bytes, resp_headers = _signed_request_bytes(
        "GET", f"/api/integrations/ledger/{body.invoice_id}/pdf", params=params
    )
    cd = resp_headers.get("Content-Disposition") or resp_headers.get("content-disposition") or ""
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.I)
    pdf_name = urllib.parse.unquote(m.group(1)) if m else f"{body.invoice_number or body.invoice_id}.pdf"

    # 3) 组装 MIME 邮件（HTML 模板正文 + PDF 附件）
    #    模板变量优先取正式发票详情（含 external_id），前端传的作兜底
    inv = _signed_request("GET", f"/api/integrations/ledger/{body.invoice_id}", None, params=params)
    inv_data = inv.get("data", inv) if isinstance(inv, dict) else {}
    ctx, html, subject = _build_invoice_email_content(template, inv_data, body)

    msg = EmailMessage()
    msg["From"] = formataddr((from_name, from_addr)) if from_name else from_addr
    msg["To"] = ", ".join(to_addrs)
    msg["Subject"] = subject
    msg.set_content("Please find the invoice PDF attached.")
    msg.add_alternative(html or "<p>Please find the invoice PDF attached.</p>", subtype="html")
    msg.add_attachment(pdf_bytes, maintype="application", subtype="pdf", filename=pdf_name)

    # 4) SMTP 发送：优先 587 STARTTLS（腾讯云出网 465 常被挡，587 实测可用），
    #    配置端口作兜底（465=SSL，其它=STARTTLS），依次尝试直到成功。
    candidates = [(587, "starttls")]
    configured = (smtp_port, "ssl" if smtp_port == 465 else "starttls")
    if configured not in candidates:
        candidates.append(configured)
    last_err = None
    for port, mode in candidates:
        try:
            if mode == "ssl":
                with smtplib.SMTP_SSL(smtp_host, port, timeout=_TIMEOUT) as s:
                    s.login(smtp_user, smtp_pass)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(smtp_host, port, timeout=_TIMEOUT) as s:
                    s.ehlo()
                    s.starttls()
                    s.ehlo()
                    s.login(smtp_user, smtp_pass)
                    s.send_message(msg)
            last_err = None
            break
        except Exception as e:
            last_err = e
            logger.warning("Invoice email SMTP attempt failed (%s:%s %s): %s", smtp_host, port, mode, e)
    if last_err is not None:
        logger.exception("Invoice email SMTP send failed: invoice_id=%s", body.invoice_id)
        raise HTTPException(status_code=502, detail=f"SMTP send failed: {last_err}")

    rec = {
        "platform": platform,
        "invoice_id": body.invoice_id,
        "external_id": ctx["external_id"],
        "invoice_number": ctx["invoice_number"],
        "replaces_invoice_number": ctx["replaces_invoice_number"],
        "sender_id": body.sender_id,
        "sender": from_addr,
        "to": to_addrs,
        "template_id": body.template_id,
        "subject": subject,
        "attachment": pdf_name,
        "operator": _operator_name(user),
        "sent_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _append_mail_send(rec)
    return {"ok": True, **rec}


class MarkInvoiceEmailSentBody(BaseModel):
    invoice_id: int
    external_id: Optional[str] = Field(None, max_length=100)
    invoice_number: Optional[str] = Field(None, max_length=50)


@router.post("/invoice-bridge/mark-invoice-email-sent")
def bridge_mark_invoice_email_sent(
    body: MarkInvoiceEmailSentBody,
    request: Request,
    x_platform_id: Optional[str] = Header(default="", alias="X-Platform-Id"),
):
    """手动确认发票邮件已发送（运营自己发了邮件、未走本平台发信时）。

    只写一条 manual 发送记录，不真发邮件、不需要 SMTP 配置；
    用于消除「待发送」红点，并在 Records 页显示「Sent」标记。按 invoice_id 幂等。
    """
    _require_config()
    user = _operator(request, x_platform_id or None)
    platform = (x_platform_id or "").strip().lower()
    existing = _read_mail_sends(platform, invoice_id=str(body.invoice_id))
    if existing:
        return {"ok": True, "already_sent": True, "record": existing[0]}
    rec = {
        "platform": platform,
        "invoice_id": body.invoice_id,
        "external_id": body.external_id or "",
        "invoice_number": body.invoice_number or "",
        "manual": True,
        "operator": _operator_name(user),
        "sent_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    _append_mail_send(rec)
    return {"ok": True, **rec}


@router.post("/invoice-bridge/approval-callback")
async def bridge_approval_callback(request: Request):
    """接收发票平台审核结果回调（APPROVED / REJECTED）。

    发票平台用 HMAC_SHA256(_SECRET, f"{X-Timestamp}.{raw_body}") 签名，±300s 防重放。
    注意：/tess/ 通道 nginx 会注入自己的 X-API-Key 覆盖发票平台所带 key，
    因此这里只验 X-Timestamp + X-Signature（签名已用共享密钥证明来源），不验 X-Api-Key。
    验签通过后打日志并返回 2xx，让发票平台标记投递成功、不再重试。
    """
    _require_config()
    raw = await request.body()
    ts = request.headers.get("X-Timestamp", "")
    sig = request.headers.get("X-Signature", "")
    try:
        ts_int = int(ts)
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Invalid X-Timestamp")
    if abs(int(time.time()) - ts_int) > 300:
        raise HTTPException(status_code=401, detail="Callback expired")
    expected = hmac.new(_SECRET.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig.lower()):
        raise HTTPException(status_code=401, detail="Invalid callback signature")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Invalid callback JSON")
    logger.info(
        "Invoice approval callback verified: external_id=%s event=%s status=%s invoice_number=%s rejected_reason=%s",
        payload.get("external_id"), payload.get("event"), payload.get("status"),
        payload.get("invoice_number"), payload.get("rejected_reason"),
    )
    return {"ok": True, "external_id": payload.get("external_id"), "status": payload.get("status")}
