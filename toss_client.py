"""토스증권 Open API 연동 클라이언트.

내 증권계좌의 보유 종목/평가금액을 조회하기 위한 최소 기능 클라이언트입니다.

인증: OAuth 2.0 Client Credentials Grant
Base URL: https://openapi.tossinvest.com
문서: https://developers.tossinvest.com/docs
스펙: https://openapi.tossinvest.com/openapi-docs/latest/openapi.json

⚠️ client_id / client_secret 은 실제 증권계좌에 접근하는 비밀키입니다.
   코드에 하드코딩하지 말고 .env 로만 관리하세요.
"""

import time

import requests

TOSS_BASE = "https://openapi.tossinvest.com"


class TossAPIError(Exception):
    """토스 API 호출 실패."""


class TossClient:
    def __init__(self, client_id: str, client_secret: str, timeout: int = 10):
        if not client_id or not client_secret:
            raise TossAPIError("TOSS_CLIENT_ID / TOSS_CLIENT_SECRET 가 설정되지 않았습니다.")
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout
        self._token: str | None = None
        self._token_expiry: float = 0.0

    # ── 인증 ──────────────────────────────────────────────
    def _get_token(self) -> str:
        # 만료 30초 전이면 재발급
        if self._token and time.time() < self._token_expiry - 30:
            return self._token

        try:
            resp = requests.post(
                f"{TOSS_BASE}/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise TossAPIError(f"토큰 요청 실패: {e}") from e

        if resp.status_code != 200:
            raise TossAPIError(f"토큰 발급 실패 (HTTP {resp.status_code}): {resp.text[:200]}")

        data = resp.json()
        token = data.get("access_token")
        if not token:
            raise TossAPIError(f"응답에 access_token 이 없습니다: {data}")

        self._token = token
        self._token_expiry = time.time() + int(data.get("expires_in", 1800))
        return token

    def _headers(self, account_seq: str | int | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self._get_token()}"}
        if account_seq is not None and str(account_seq) != "":
            # X-Tossinvest-Account 에는 계좌번호(accountNo)가 아니라 accountSeq 를 넣는다.
            headers["X-Tossinvest-Account"] = str(account_seq)
        return headers

    def _get(self, path: str, account_seq: str | int | None = None) -> dict:
        try:
            resp = requests.get(
                f"{TOSS_BASE}{path}",
                headers=self._headers(account_seq),
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise TossAPIError(f"요청 실패({path}): {e}") from e

        if resp.status_code == 401:
            raise TossAPIError("인증 실패(401). client_id/secret 또는 권한을 확인하세요.")
        if resp.status_code != 200:
            raise TossAPIError(f"API 오류({path}, HTTP {resp.status_code}): {resp.text[:300]}")
        return resp.json()

    # ── 조회 ──────────────────────────────────────────────
    def get_accounts(self) -> list[dict]:
        """보유 계좌 목록 조회. 각 항목: accountNo, accountSeq, accountType."""
        data = self._get("/api/v1/accounts")
        result = data.get("result")
        if isinstance(result, list):
            return result
        return _as_list(data, ("accounts", "data", "result"))

    def resolve_account(self, account_hint: str | None = None) -> dict:
        """계좌 힌트(accountSeq 또는 accountNo)로 계좌를 고른다. 없으면 첫 계좌."""
        accounts = self.get_accounts()
        if not accounts:
            raise TossAPIError("연결된 계좌를 찾을 수 없습니다.")

        if account_hint:
            wanted = str(account_hint).strip()
            for acc in accounts:
                if str(acc.get("accountSeq")) == wanted or str(acc.get("accountNo")) == wanted:
                    return acc
            raise TossAPIError(
                f"등록된 계좌 `{wanted}` 를 찾을 수 없습니다. "
                "계좌번호 또는 accountSeq 를 확인하세요."
            )
        return accounts[0]

    def get_holdings(self, account_seq: str | int) -> dict:
        """특정 계좌의 보유 종목 + 통화별 합계 조회.

        반환:
          holdings: 정규화된 종목 리스트
          total_eval_krw / total_eval_usd
          total_profit_krw / total_profit_usd
          profit_rate: 전체 손익률(%) — 원화 환산 기준
        """
        data = self._get("/api/v1/holdings", account_seq=account_seq)
        result = data.get("result")
        if isinstance(result, dict):
            raw_list = result.get("items") or []
            market_value = ((result.get("marketValue") or {}).get("amount") or {})
            profit_loss = result.get("profitLoss") or {}
            profit_amount = profit_loss.get("amount") or {}
            profit_rate = _to_float(profit_loss.get("rate")) * 100.0
        else:
            raw_list = _as_list(data, ("holdings", "stocks", "items", "data", "result"))
            market_value, profit_amount, profit_rate = {}, {}, 0.0

        holdings = [_normalize_holding(item) for item in raw_list]
        return {
            "holdings": holdings,
            "total_eval_krw": _to_float(market_value.get("krw") if isinstance(market_value, dict) else None),
            "total_eval_usd": _to_float(market_value.get("usd") if isinstance(market_value, dict) else None),
            "total_profit_krw": _to_float(profit_amount.get("krw") if isinstance(profit_amount, dict) else None),
            "total_profit_usd": _to_float(profit_amount.get("usd") if isinstance(profit_amount, dict) else None),
            "profit_rate": profit_rate,
        }


# ── 유틸: 다양한 응답 구조/필드명에 대응 ─────────────────────
def _as_list(data, candidate_keys: tuple[str, ...]) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in candidate_keys:
            value = data.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                for inner in ("items", "list", "content"):
                    if isinstance(value.get(inner), list):
                        return value[inner]
    return []


def _pick(item: dict, keys: tuple[str, ...], default=None):
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return default


def _to_float(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_holding(item: dict) -> dict:
    """토스 응답의 보유종목 1건을 공통 형식으로 변환.

    공식 스펙(HoldingsItem): quantity/lastPrice/averagePurchasePrice 는 문자열,
    profitLoss.rate 는 소수비율(0.1077 = 10.77%).
    """
    name = _pick(item, ("name", "stockName", "productName", "koreanName"), "")
    symbol = _pick(item, ("symbol", "code", "stockCode", "shortCode", "isin"), "")
    quantity = _to_float(_pick(item, ("quantity", "qty", "holdingQuantity", "balanceQty")))
    avg_price = _to_float(
        _pick(item, ("averagePurchasePrice", "averagePrice", "avgPrice", "purchasePrice", "buyPrice"))
    )
    cur_price = _to_float(
        _pick(item, ("lastPrice", "currentPrice", "price", "closePrice"))
    )
    currency = _pick(item, ("currency", "currencyCode"), "KRW")

    market_value = item.get("marketValue")
    if isinstance(market_value, dict):
        eval_amount = _to_float(_pick(market_value, ("amount", "amountAfterCost", "evaluationAmount")))
    else:
        eval_amount = _to_float(
            _pick(item, ("evaluationAmount", "evalAmount", "valuationAmount", "currentAmount", "amount"))
        )

    profit_loss = item.get("profitLoss")
    if isinstance(profit_loss, dict):
        profit = _to_float(_pick(profit_loss, ("amount", "amountAfterCost", "profitLoss", "profit")))
        # 공식 스펙: rate 는 소수비율 → 퍼센트로 변환
        rate_raw = _to_float(_pick(profit_loss, ("rate", "rateAfterCost", "profitLossRate", "profitRate")))
        profit_rate = rate_raw * 100.0
    else:
        profit = _to_float(_pick(item, ("profitLoss", "profit", "evalProfit", "gainLoss")))
        profit_rate = _to_float(_pick(item, ("profitLossRate", "profitRate", "returnRate", "rate")))

    # 평가금액이 없으면 수량 * 현재가로 보완
    if not eval_amount and quantity and cur_price:
        eval_amount = quantity * cur_price
    # 손익률이 없고 매입가/현재가가 있으면 계산
    if not profit_rate and avg_price and cur_price:
        profit_rate = (cur_price - avg_price) / avg_price * 100
    if not profit and avg_price and quantity:
        profit = (cur_price - avg_price) * quantity

    return {
        "name": name or symbol,
        "symbol": symbol,
        "quantity": quantity,
        "avg_price": avg_price,
        "current_price": cur_price,
        "eval_amount": eval_amount,
        "profit": profit,
        "profit_rate": profit_rate,
        "currency": currency,
        "_raw": item,
    }
