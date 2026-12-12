"""Intraday Liquidity & Event Alert Monitor with Webhook (Discord/Slack) & Telegram Push.

Pure Python stdlib HTTP delivery + deterministic alert evaluation.
Can be invoked both from the Streamlit dashboard and as an unattended background CLI:
    python -m core.alert_monitor --once --scenario scenario_b_high_leverage
    python -m core.alert_monitor --mode tws --port 7497 --interval 60 --webhook https://...
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import time
from typing import List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

from pydantic import BaseModel, Field

from core.macro_context import CalendarEvent, MacroContextProvider, _us_eastern_tz
from core.models import AccountSummary, Position

_TAIPEI_TZ = timezone(timedelta(hours=8))


def is_us_market_open(
    now_utc: Optional[datetime] = None,
    session_mode: str = "rth",
) -> Tuple[bool, str]:
    """判斷目前是否處於美股開盤時段（自動考量美東冬／夏令時差）。

    session_mode:
      - "rth": 美股正規盤（美東週一～週五 09:30–16:00）
      - "23x5": 美股 23/5 全時段（美東週日 21:00 ～ 週五 20:00，扣除每日 20:00–21:00 系統維護）
      - "always": 不限時段（全天候）
    """
    mode = (session_mode or "rth").strip().lower()
    if mode == "always":
        return True, "全天候推播模式（不限開盤時段）"

    ref_utc = now_utc or datetime.now(timezone.utc)
    if ref_utc.tzinfo is None:
        ref_utc = ref_utc.replace(tzinfo=timezone.utc)
    et_tz = _us_eastern_tz(ref_utc.date())
    et_now = ref_utc.astimezone(et_tz)
    wd = et_now.weekday()  # 0=Mon .. 4=Fri, 5=Sat, 6=Sun
    hm = et_now.hour * 60 + et_now.minute
    et_str = et_now.strftime("%Y-%m-%d %H:%M ET")

    if mode == "23x5":
        # 週六全日休市；週五 20:00 ET 後休市；週日 21:00 ET 前休市
        if wd == 5:
            return False, f"目前為美股週末休市（{et_str}），暫停自動推播。"
        if wd == 4 and hm >= 20 * 60:
            return False, f"目前為美股週末休市（{et_str}），暫停自動推播。"
        if wd == 6 and hm < 21 * 60:
            return False, f"目前為美股週末休市（{et_str}，週日 21:00 ET 開夜盤），暫停自動推播。"
        # 週一～週四 20:00–21:00 ET 每日系統維護休市 1 小時
        if wd in (0, 1, 2, 3) and (20 * 60 <= hm < 21 * 60):
            return False, f"目前為美股 23/5 每日系統維護時段 20:00–21:00 ET（{et_str}），暫停自動推播。"
        return True, f"美股 23/5 交易時段進行中（{et_str}）"

    # 預設 rth：美東週一～週五 09:30–16:00
    if wd <= 4 and (9 * 60 + 30 <= hm < 16 * 60):
        return True, f"美股正規盤開盤中（{et_str}）"
    return False, f"目前非美股正規盤時段（{et_str}；開盤為美東週一～五 09:30–16:00），暫停自動推播。"


class AlertItem(BaseModel):
    """單筆風控巡檢警示項目。"""

    severity: str = Field(..., description="CRITICAL / WARNING / INFO")
    code: str = Field(..., description="警示代碼：EL_NEGATIVE / CUSHION_CRIT / CUSHION_WARN / UNPROTECTED_POS / IMMINENT_EVENT")
    title: str
    detail: str


class AlertConfig(BaseModel):
    """盤中監控與推播設定。"""

    cushion_warn_pct: float = Field(15.0, ge=1.0, le=50.0)
    cushion_crit_pct: float = Field(10.0, ge=0.5, le=40.0)
    warn_unprotected_positions: bool = Field(True)
    upcoming_event_days: int = Field(3, ge=0, le=30)
    channel: str = Field("none", description="none / webhook / telegram")
    market_hours_only: bool = Field(True, description="僅於美股開盤時段才自動發送推播")
    session_mode: str = Field("rth", description="rth=美股正規盤 / 23x5=美股23/5全時段 / always=全天候")
    webhook_url: str = Field("", description="Discord / Slack / 自訂 JSON Webhook URL")
    telegram_bot_token: str = Field("", description="Telegram Bot Token")
    telegram_chat_id: str = Field("", description="Telegram Chat ID")


def evaluate_account_alerts(
    summary: AccountSummary,
    positions: List[Position],
    upcoming_events: Optional[List[CalendarEvent]] = None,
    config: Optional[AlertConfig] = None,
) -> List[AlertItem]:
    """依目前帳戶水位、持倉停損狀態與近期重大事件產生客觀警示清單。"""
    cfg = config or AlertConfig()
    alerts: List[AlertItem] = []

    cushion_pct = (summary.cushion * 100.0) if summary.cushion is not None else None
    if summary.excess_liquidity <= 0:
        alerts.append(
            AlertItem(
                severity="CRITICAL",
                code="EL_NEGATIVE",
                title="超額流動性歸零或轉負（IBKR 自動平倉違規線）",
                detail=f"Excess Liquidity = ${summary.excess_liquidity:,.0f}（NLV ${summary.net_liquidation:,.0f}，MMR ${summary.maint_margin_req:,.0f}）。",
            )
        )
    elif cushion_pct is not None and cushion_pct < cfg.cushion_crit_pct:
        alerts.append(
            AlertItem(
                severity="CRITICAL",
                code="CUSHION_CRIT",
                title=f"IB Cushion 低於危急線 ({cfg.cushion_crit_pct:.1f}%)",
                detail=f"目前 Cushion = {cushion_pct:.1f}%（Excess Liquidity ${summary.excess_liquidity:,.0f}）。",
            )
        )
    elif cushion_pct is not None and cushion_pct < cfg.cushion_warn_pct:
        alerts.append(
            AlertItem(
                severity="WARNING",
                code="CUSHION_WARN",
                title=f"IB Cushion 低於警戒線 ({cfg.cushion_warn_pct:.1f}%)",
                detail=f"目前 Cushion = {cushion_pct:.1f}%（Excess Liquidity ${summary.excess_liquidity:,.0f}）。",
            )
        )

    if cfg.warn_unprotected_positions:
        unprotected = [p.symbol for p in positions if p.asset_class.value == "STK" and p.stop_loss_price is None]
        if unprotected:
            alerts.append(
                AlertItem(
                    severity="WARNING",
                    code="UNPROTECTED_POS",
                    title=f"偵測到 {len(unprotected)} 檔未設停損持倉",
                    detail=f"未設停損標的：{', '.join(unprotected)}（可於戰情室依 2×ATR(14) 試算並補掛獨立 STP 停損單）。",
                )
            )

    if upcoming_events and cfg.upcoming_event_days >= 0:
        imminent = [
            ev
            for ev in upcoming_events
            if ev.days_until is not None and 0 <= ev.days_until <= cfg.upcoming_event_days
        ]
        if imminent:
            ev_lines = "; ".join(
                f"D-{ev.days_until} {ev.event_date} 台北 {ev.taipei_time_label or '-'} {ev.title}"
                for ev in imminent[:3]
            )
            alerts.append(
                AlertItem(
                    severity="WARNING",
                    code="IMMINENT_EVENT",
                    title=f"未來 {cfg.upcoming_event_days} 天內有 {len(imminent)} 項高波動事件",
                    detail=ev_lines,
                )
            )

    return alerts


def format_alert_message(summary: AccountSummary, alerts: List[AlertItem]) -> str:
    """組合推播訊息（純客觀數據與台北時間戳，不含投資建議或勸誡語氣）。"""
    now_tpe = datetime.now(_TAIPEI_TZ).strftime("%Y-%m-%d %H:%M 台北")
    cush_str = f"{summary.cushion * 100.0:.1f}%" if summary.cushion is not None else "N/A"
    header = (
        f"[LiquidityGuard AI 盤中巡檢] {now_tpe}\n"
        f"帳戶：{summary.account_id} ｜ NLV: ${summary.net_liquidation:,.0f} ｜ "
        f"Excess Liq: ${summary.excess_liquidity:,.0f} ｜ Cushion: {cush_str}"
    )
    if not alerts:
        return f"{header}\n狀態：✅ 正常（未觸發設定之水位、未設停損或近期事件警示）"
    lines = [header, f"觸發警示數：{len(alerts)} 項"]
    for a in alerts:
        badge = "🔴 [危急]" if a.severity == "CRITICAL" else "🟡 [警戒]"
        lines.append(f"{badge} {a.title} — {a.detail}")
    return "\n".join(lines)


def send_alert_notification(
    config: AlertConfig,
    message: str,
    *,
    force_test: bool = False,
    now_utc: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """透過純標準庫將巡檢訊息送至 Webhook (Discord/Slack/自訂) 或 Telegram Bot。

    預設僅於美股開盤時段（依 config.session_mode）才推播；手動按測試按鈕可傳 force_test=True。
    """
    ch = (config.channel or "none").strip().lower()
    if ch == "none":
        return False, "尚未選擇推播管道（目前為僅畫面顯示）。"

    if (not force_test) and config.market_hours_only:
        is_open, reason = is_us_market_open(now_utc=now_utc, session_mode=config.session_mode)
        if not is_open:
            return False, reason

    if ch == "webhook":
        url = config.webhook_url.strip()
        if not (url.startswith("https://") or url.startswith("http://")):
            return False, "請輸入有效的 Webhook URL（需以 https:// 或 http:// 開頭）。"
        payload = json.dumps({"content": message, "text": message}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "LiquidityGuard-AI/1.0"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                code = getattr(resp, "status", 200)
            return True, f"已成功發送 Webhook 推播（HTTP {code}）。"
        except urllib.error.HTTPError as exc:
            return False, f"Webhook 回傳錯誤 HTTP {exc.code}：{exc.reason}"
        except Exception as exc:
            return False, f"Webhook 發送失敗：{type(exc).__name__}: {exc}"

    if ch == "telegram":
        token = config.telegram_bot_token.strip()
        chat_id = config.telegram_chat_id.strip()
        if not token or not chat_id:
            return False, "請同時填寫 Telegram Bot Token 與 Chat ID。"
        api_url = f"https://api.telegram.org/bot{token}/sendMessage"
        form = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode("utf-8")
        req = urllib.request.Request(api_url, data=form, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                code = getattr(resp, "status", 200)
            return True, f"已成功發送 Telegram 推播（HTTP {code}）。"
        except urllib.error.HTTPError as exc:
            return False, f"Telegram API 錯誤 HTTP {exc.code}：{exc.reason}"
        except Exception as exc:
            return False, f"Telegram 發送失敗：{type(exc).__name__}: {exc}"

    return False, f"不支援的推播管道：{ch}"


def _run_cli() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="LiquidityGuard AI 盤中背景巡檢與推播排程器")
    parser.add_argument("--mode", choices=["mock", "tws"], default="mock", help="mock=內建模擬帳本, tws=連線本機 IBKR TWS")
    parser.add_argument("--scenario", default="scenario_b_high_leverage", help="模擬劇本代號（僅 mock 模式）")
    parser.add_argument("--host", default="127.0.0.1", help="TWS Host")
    parser.add_argument("--port", type=int, default=7497, help="TWS Port (Paper=7497)")
    parser.add_argument("--client-id", type=int, default=28, help="TWS Client ID")
    parser.add_argument("--interval", type=int, default=60, help="巡檢間隔秒數（預設 60 秒）")
    parser.add_argument(
        "--session",
        choices=["rth", "23x5", "always"],
        default="rth",
        help="推播時段：rth=僅美股正規盤(預設)、23x5=美股23/5全時段、always=全天候",
    )
    parser.add_argument("--force", action="store_true", help="忽略休市限制強制發送（僅供手動測試）")
    parser.add_argument("--once", action="store_true", help="僅巡檢一次即結束")
    parser.add_argument("--webhook", default=os.getenv("LG_WEBHOOK_URL", ""), help="Discord / Slack / 自訂 Webhook URL")
    parser.add_argument("--tg-token", default=os.getenv("LG_TELEGRAM_BOT_TOKEN", ""), help="Telegram Bot Token")
    parser.add_argument("--tg-chat-id", default=os.getenv("LG_TELEGRAM_CHAT_ID", ""), help="Telegram Chat ID")
    args = parser.parse_args()

    from core.ib_live_adapter import LiveIBAdapter
    from core.ib_mock_adapter import MockIBAdapter
    from core.market_data import MarketDataProvider

    md = MarketDataProvider(data_mode="live" if args.mode == "tws" else "demo")
    mp = MacroContextProvider()
    if args.mode == "tws":
        broker = LiveIBAdapter(md, host=args.host, port=args.port, client_id=args.client_id)
        ok, msg = broker.connect()
        if not ok:
            raise SystemExit(f"無法連線 TWS：{msg}")
    else:
        broker = MockIBAdapter(md, args.scenario)

    channel = "webhook" if args.webhook else ("telegram" if (args.tg_token and args.tg_chat_id) else "none")
    cfg = AlertConfig(
        channel=channel,
        market_hours_only=(args.session != "always"),
        session_mode=args.session,
        webhook_url=args.webhook,
        telegram_bot_token=args.tg_token,
        telegram_chat_id=args.tg_chat_id,
    )

    try:
        while True:
            is_open, session_note = is_us_market_open(session_mode=args.session)
            if (not is_open) and (not args.force):
                now_tpe = datetime.now(_TAIPEI_TZ).strftime("%Y-%m-%d %H:%M 台北")
                print(f"[{now_tpe}] ⏸️ 休市中・暫停推播：{session_note}", flush=True)
                if args.once:
                    break
                time.sleep(max(10, args.interval))
                continue

            summary = broker.get_account_summary()
            positions = broker.get_positions()
            held = [p.symbol for p in positions if p.asset_class.value == "STK"]
            evs = mp.get_upcoming_events(held_symbols=held, days_ahead=14, data_mode=md.data_mode)
            alerts = evaluate_account_alerts(summary, positions, evs, cfg)
            msg_text = format_alert_message(summary, alerts)
            print(msg_text, flush=True)
            if alerts and cfg.channel != "none":
                sent, info = send_alert_notification(cfg, msg_text, force_test=args.force)
                print(f"-> 推播結果：{info} (ok={sent})", flush=True)
            if args.once:
                break
            time.sleep(max(10, args.interval))
    finally:
        if args.mode == "tws" and hasattr(broker, "disconnect"):
            broker.disconnect()


if __name__ == "__main__":
    _run_cli()
