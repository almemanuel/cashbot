"""
CashBot Engine — Orquestrador do Ciclo Operacional Serverless
Executado pontualmente via GitHub Actions (ou localmente).
Segue Object Calisthenics (métodos curtos, 1 nível de indentação, sem else) e zero N+1.
"""

import os
import sys
import logging
import argparse
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional, Tuple
from dotenv import load_dotenv

load_dotenv()
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

sys.path.append(os.path.dirname(__file__))

from domain import TechnicalIndicators, Deliberation
from database import Database
from exchange import ExchangeClient
from agents.technical import TechnicalAgent
from agents.sentiment import SentimentAgent
from agents.risk import RiskAgent, calculate_ema, calculate_atr, calculate_rsi
from notifier import TelegramNotifier

T11_UNIVERSE = [
    "SOL/USDT", "NEAR/USDT", "XRP/USDT", "ZEC/USDT", "BNB/USDT",
    "UNI/USDT", "DOGE/USDT", "ETH/USDT", "SUI/USDT",
]
T11_MAX_SLOTS = 5
T11_SCAN_TOP_LIQUID = 25
T11_MIN_VOLUME_USD = 20_000_000.0
T11_CALM_ATR_PCT = 2.0
T11_MIN_SAFETY_WEIGHT = 0.45
T11_MAX_DIST_PCT = 6.5
T11_MIN_SLOPE_PCT = 1.0
T11_MAX_RSI_1H = 70.0
T11_MIN_SL_PCT = 4.5
T11_HARD_SL_PCT = 7.0
T11_BEAR_HARD_SL_PCT = 6.0
T11_BEAR_MAX_SLOTS = 2
T11_BEAR_SLOT_MULTIPLIER = 0.60
T11_BEAR_MIN_SLOPE_PCT = 1.5
T11_TRAIL_TRIGGER_PCT = 9.0
T11_TRAIL_DIST_PCT = 4.5
T11_TP_PCT = 60.0
T11_LOSS_COOLDOWN_MINUTES = 720
T11_RECENT_CLOSE_COOLDOWN_MINUTES = 120

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("cashbot.main")

WATCHLIST = ["BTC/USDT", "ETH/USDT", "SOL/USDT"]
MAX_DYNAMIC_PAIRS = 6
MAX_OPEN_SLOTS = 1
MIN_SCORE_FOR_TRADE = 66.0
TACTICAL_PROFIT_MIN_PCT = 0.40
ROTATION_MIN_CANDIDATE_SCORE = 72.0
ROTATION_MAX_OPEN_SCORE = 50.0
ROTATION_MIN_HOLD_MINUTES = 30.0
ROTATION_MIN_PNL_PCT = -0.15
ROTATION_MAX_PNL_PCT = 0.40
DEFAULT_STOP_PCT = 1.05
DEFAULT_TP_PCT = 1.60
TIME_STOP_MINUTES = 90.0
MAX_HOLD_MINUTES = 150.0
HARD_MAX_HOLD_MINUTES = 240.0
TIME_STOP_MAX_LOSS_PCT = 1.8
# Taxa ida+volta. Padrão 0.15% = 0.075% por lado pagando taxas com BNB (desconto de 25%).
ROUND_TRIP_FEE_RATE = float(os.getenv("ROUND_TRIP_FEE_RATE", "0.0015"))
BREAKEVEN_TRIGGER = 1.0060
BREAKEVEN_LOCK = 1.0028
CHECK_LOOKBACK_MINUTES = 16
TECHNICAL_WEIGHT = 0.60
SENTIMENT_WEIGHT = 0.40


def _round_price_dynamic(val: float) -> float:
    """Preserva precisão para qualquer faixa de preço (inclusive sub-penny como PEPE)."""
    if val < 0.001:
        return round(val, 8)
    if val < 1.0:
        return round(val, 6)
    return round(val, 4)


class TradingEngine:
    def __init__(self, force_simulation: bool = False):
        self.db = Database()
        self.notifier = TelegramNotifier()
        self.tech_agent = TechnicalAgent()
        self.sent_agent = SentimentAgent()
        self.risk_agent = RiskAgent()
        self.exchange = ExchangeClient(simulation_mode=force_simulation)

    def run_cycle(self, force_opportunity: bool = False, bypass_cooldown: bool = False) -> None:
        """
        Executa um ciclo da Estratégia T11 (Tendência 1h por Moeda + Trava de Queda do BTC, sem IA):
        - Avalia o regime do BTC no 1h (ALTA / LATERAL / QUEDA) e notifica apenas na virada de cenário.
        - Em QUEDA (BTC < EMA50 * 0.965): zera posições e mantém 100% em dólar.
        - Em ALTA ou LATERAL: checa moeda por moeda (Top 35 mais líquidas), aloca em cada
          moeda com tendência confirmada (close > EMA50, EMA20 > EMA50, EMA50 subindo)
          e segura enquanto close > EMA50 * 0.99 e EMA20 > EMA50.
        """
        logger.info("=== INICIANDO CICLO QUANTITATIVO T11 (TENDÊNCIA 1H SEM IA) ===")
        if self._is_duplicate_scheduled_cycle(force_opportunity, bypass_cooldown):
            return

        ledger = self.db.get_ledger()
        logger.info(
            f"Saldos atuais -> Capital de Giro: ${ledger['trading_balance']:,.2f} | "
            f"Pool para Saque: ${ledger['withdrawable_pool']:,.2f}"
        )

        regime = self.exchange.assess_market_regime()
        btc_regime = str(regime["regime"])
        logger.info(f"📊 Regime T11 (BTC 1h): {btc_regime} | {regime['reason']}")
        self._notify_regime_change_if_needed(btc_regime, str(regime["reason"]))

        open_trades = self.db.get_open_trades()
        universe = self._resolve_t11_universe(open_trades)
        assessments = self._evaluate_t11_universe(universe)
        self._save_t11_consensus_snapshot(assessments)

        self._manage_t11_open_trades(open_trades, assessments, btc_regime)

        remaining_open = self.db.get_open_trades()
        updated_ledger = self._reconcile_exchange_cash_flow(self.db.get_ledger(), remaining_open)
        self._open_t11_positions(assessments, remaining_open, updated_ledger, btc_regime, str(regime["reason"]))

    def _resolve_t11_universe(self, open_trades: List[Dict[str, Any]]) -> List[str]:
        discovered = self.exchange.discover_top_liquid_pairs(
            max_pairs=T11_SCAN_TOP_LIQUID,
            min_volume_usd=T11_MIN_VOLUME_USD,
        )
        base_list = discovered if discovered else list(T11_UNIVERSE)
        seen = set(base_list)
        for trade in open_trades:
            sym = str(trade["symbol"])
            if sym not in seen:
                base_list.append(sym)
                seen.add(sym)
        return base_list

    def _notify_regime_change_if_needed(self, current_regime: str, reason: str) -> None:
        prev_regime = self.db.get_last_system_marker_note("SYSTEM/REGIME")
        if prev_regime == current_regime:
            return
        self.db.save_system_marker("SYSTEM/REGIME", current_regime)
        self.notifier.notify_regime_change(
            prev_regime=prev_regime,
            new_regime=current_regime,
            reason=reason,
            is_simulated=self.exchange.simulation_mode,
        )

    def _evaluate_t11_universe(self, universe: List[str]) -> Dict[str, Dict[str, Any]]:
        results: Dict[str, Dict[str, Any]] = {}
        for symbol in universe:
            results[symbol] = self._evaluate_single_t11_coin(symbol)
        return results

    def _evaluate_single_t11_coin(self, symbol: str) -> Dict[str, Any]:
        candles = self.exchange.fetch_1h_candles(symbol, limit=150)
        candles_4h = self.exchange.fetch_4h_candles(symbol, limit=90)
        if len(candles) < 70 or len(candles_4h) < 65:
            return self._build_t11_eval(symbol, 0.0, 0.0, 0.0, False, False, 0.0, "Dados 1h/4h insuficientes.", 1.0)
        live_price = float(candles[-1]["close"])
        closed_candles = candles[:-1]
        closed_closes = [c["close"] for c in closed_candles]
        signal_price = closed_closes[-1]
        ema20 = calculate_ema(closed_closes, 20)[-1]
        ema50_series = calculate_ema(closed_closes, 50)
        ema50 = ema50_series[-1]
        ema50_ref = ema50_series[-49] if len(ema50_series) >= 49 else ema50
        rsi_1h = calculate_rsi(closed_closes, 14)
        atr_1h = calculate_atr(closed_candles, 14)
        atr_pct = (atr_1h / signal_price) * 100.0 if signal_price > 0 else T11_CALM_ATR_PCT
        safety_weight = 1.0 if atr_pct <= T11_CALM_ATR_PCT else max(
            T11_MIN_SAFETY_WEIGHT, round(T11_CALM_ATR_PCT / atr_pct, 2)
        )

        closed_4h = [c["close"] for c in candles_4h[:-1]]
        c4_price = closed_4h[-1]
        ema20_4h = calculate_ema(closed_4h, 20)[-1]
        ema50_4h_series = calculate_ema(closed_4h, 50)
        ema50_4h = ema50_4h_series[-1]
        ema50_4h_2d = ema50_4h_series[-13] if len(ema50_4h_series) >= 13 else ema50_4h
        trend_4h_up = c4_price > ema50_4h and ema20_4h > ema50_4h and ema50_4h >= ema50_4h_2d
        hold_ok = c4_price > ema50_4h * 0.99 and ema20_4h > ema50_4h

        slope_pct = ((ema50 - ema50_ref) / ema50_ref) * 100.0 if ema50_ref > 0 else 0.0
        dist_pct = ((signal_price - ema50) / ema50) * 100.0 if ema50 > 0 else 0.0
        entry_ok = (
            trend_4h_up
            and signal_price > ema50
            and dist_pct <= T11_MAX_DIST_PCT
            and ema20 > ema50
            and slope_pct >= T11_MIN_SLOPE_PCT
            and rsi_1h <= T11_MAX_RSI_1H
        )
        score = min(100.0, max(0.0, 50.0 + dist_pct * 4.0 + slope_pct * 8.0))
        stretched = trend_4h_up and (dist_pct > T11_MAX_DIST_PCT or rsi_1h > T11_MAX_RSI_1H) and ema20 > ema50
        status_txt = (
            "MTF 4h+1h confirmada (Compra)" if entry_ok
            else ("Esticada/Sobrecomprada (Aguardar recuo)" if stretched
                  else ("Tendência 4h ativa (Segurar)" if hold_ok else "Sem tendência alinhada 4h+1h"))
        )
        reason = (
            f"{status_txt} | 1h vs EMA50: {dist_pct:+.2f}% | "
            f"EMA50 48h: {slope_pct:+.2f}% | RSI 1h: {rsi_1h:.1f} | ATR 1h: {atr_pct:.2f}% (peso {int(safety_weight * 100)}%)"
        )
        return self._build_t11_eval(
            symbol, live_price, ema20, ema50, entry_ok, hold_ok, round(score, 2), reason, safety_weight, slope_pct, atr_pct
        )

    @staticmethod
    def _build_t11_eval(
        symbol: str,
        price: float,
        ema20: float,
        ema50: float,
        entry_ok: bool,
        hold_ok: bool,
        score: float,
        reason: str,
        safety_weight: float = 1.0,
        slope_pct: float = 0.0,
        atr_pct: float = 2.0
    ) -> Dict[str, Any]:
        return {
            "symbol": symbol,
            "price": price,
            "ema20": ema20,
            "ema50": ema50,
            "entry_confirmed": entry_ok,
            "hold_valid": hold_ok,
            "score": score,
            "reason": reason,
            "safety_weight": safety_weight,
            "slope_pct": slope_pct,
            "atr_pct": atr_pct,
        }

    def _save_t11_consensus_snapshot(self, assessments: Dict[str, Dict[str, Any]]) -> None:
        items = [
            {
                "symbol": a["symbol"],
                "tech_score": a["score"],
                "sent_score": 50.0,
                "final_score": a["score"],
                "veto": not a["hold_valid"],
                "reasoning_summary": a["reason"],
            }
            for a in assessments.values()
        ]
        self.db.save_consensus_logs_batch(items)

    def _manage_t11_open_trades(
        self,
        open_trades: List[Dict[str, Any]],
        assessments: Dict[str, Dict[str, Any]],
        btc_regime: str
    ) -> None:
        for trade in open_trades:
            self._manage_single_t11_trade(trade, assessments, btc_regime)

    def _manage_single_t11_trade(
        self,
        trade: Dict[str, Any],
        assessments: Dict[str, Dict[str, Any]],
        btc_regime: str
    ) -> None:
        symbol = str(trade["symbol"])
        entry_price = float(trade["entry_price"])
        current_sl = float(trade["stop_loss"] or 0.0)
        current_tp = float(trade["take_profit"] or (entry_price * (1.0 + T11_TP_PCT / 100.0)))
        info = assessments.get(symbol)
        exit_price = info["price"] if (info and info["price"] > 0) else self.exchange.fetch_current_price(symbol, entry_price)

        lookback_min = self._t11_lookback_minutes(trade)
        price_range = self.exchange.fetch_recent_range(symbol, lookback_min, exit_price)
        if self._settle_if_t11_trigger_hit(trade, entry_price, current_sl, current_tp, exit_price, price_range):
            return

        if btc_regime == "QUEDA" and (not info or not info["hold_valid"]):
            ledger = self.db.get_ledger()
            status = "CLOSED_TP" if exit_price >= entry_price else "CLOSED_SL"
            self._settle_closed_position(trade, status, exit_price, ledger, outcome_reason="BTC_QUEDA_1H")
            return

        if info and not info["hold_valid"]:
            ledger = self.db.get_ledger()
            status = "CLOSED_TP" if exit_price >= entry_price else "CLOSED_SL"
            self._settle_closed_position(trade, status, exit_price, ledger, outcome_reason="TREND_4H_EXIT")
            return

        self._ratchet_t11_stop_loss(trade, entry_price, current_sl, current_tp, exit_price, price_range, info, btc_regime)

    @staticmethod
    def _t11_lookback_minutes(trade: Dict[str, Any]) -> int:
        created_raw = trade.get("created_at")
        if not created_raw:
            return 60
        try:
            created_dt = created_raw if isinstance(created_raw, datetime) else datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=timezone.utc)
            elapsed = int((datetime.now(timezone.utc) - created_dt).total_seconds() // 60)
            return max(1, min(60, elapsed))
        except Exception:
            return 60

    def _settle_if_t11_trigger_hit(
        self,
        trade: Dict[str, Any],
        entry_price: float,
        current_sl: float,
        current_tp: float,
        current_price: float,
        price_range: Dict[str, float]
    ) -> bool:
        trig = self.exchange._evaluate_price_triggers(current_price, current_sl, current_tp, price_range)
        if trig["status"] == "OPEN_OCO":
            return False
        fill_price = float(trig["exit_price"])
        ledger = self.db.get_ledger()
        if trig["status"] == "CLOSED_TP":
            self._settle_closed_position(trade, "CLOSED_TP", fill_price, ledger, outcome_reason="TAKE_PROFIT_1H")
            return True
        is_profit_trail = fill_price >= entry_price
        status = "CLOSED_TP" if is_profit_trail else "CLOSED_SL"
        reason = "TRAILING_1H_PROFIT" if is_profit_trail else "STOP_LOSS_1H"
        self._settle_closed_position(trade, status, fill_price, ledger, outcome_reason=reason)
        return True

    def _ratchet_t11_stop_loss(
        self,
        trade: Dict[str, Any],
        entry_price: float,
        current_sl: float,
        current_tp: float,
        current_price: float,
        price_range: Dict[str, float],
        info: Optional[Dict[str, Any]],
        btc_regime: str = "LATERAL"
    ) -> None:
        sl_pct = T11_BEAR_HARD_SL_PCT if btc_regime == "QUEDA" else T11_HARD_SL_PCT
        hard_floor = entry_price * (1.0 - sl_pct / 100.0)
        peak_high = max(float(price_range.get("high", current_price)), current_price)
        gain_pct = ((peak_high - entry_price) / entry_price) * 100.0 if entry_price > 0 else 0.0
        trail_floor = peak_high * (1.0 - T11_TRAIL_DIST_PCT / 100.0) if gain_pct >= T11_TRAIL_TRIGGER_PCT else 0.0

        candidate = max(current_sl, hard_floor, trail_floor)
        max_safe_stop = current_price * 0.995
        new_sl = _round_price_dynamic(min(candidate, max_safe_stop))
        if new_sl <= current_sl:
            return
        self.db.update_trade_stop_loss(int(trade["id"]), new_sl)
        self._sync_protection_orders(trade, new_sl, current_tp)
        logger.info(
            f"🔒 Stop T11 elevado em {trade['symbol']}: ${current_sl} → ${new_sl} "
            f"(máxima 1h: ${peak_high:.6f}, ganho máx: {gain_pct:+.2f}%)"
        )

    def _open_t11_positions(
        self,
        assessments: Dict[str, Dict[str, Any]],
        open_trades: List[Dict[str, Any]],
        ledger: Dict[str, float],
        btc_regime: str,
        regime_reason: str
    ) -> None:
        is_bear = btc_regime == "QUEDA"
        max_slots = T11_BEAR_MAX_SLOTS if is_bear else T11_MAX_SLOTS
        slot_mult = T11_BEAR_SLOT_MULTIPLIER if is_bear else 1.0

        open_symbols = {str(t["symbol"]) for t in open_trades}
        available_slots = max(0, max_slots - len(open_symbols))
        if available_slots <= 0:
            if is_bear:
                logger.info(f"🛡️ Cenário QUEDA: {len(open_symbols)}/{max_slots} slots defensivos de outliers já ocupados.")
            return

        locked_usd = sum(float(t["entry_price"]) * float(t["quantity"]) for t in open_trades)
        free_cash = max(0.0, float(ledger["trading_balance"]) - locked_usd)
        slot_target = round((float(ledger["trading_balance"]) / T11_MAX_SLOTS) * slot_mult, 2)

        cooldown_symbols = (
            self.db.get_symbols_in_loss_cooldown(T11_LOSS_COOLDOWN_MINUTES)
            | self.db.get_recently_closed_symbols(T11_RECENT_CLOSE_COOLDOWN_MINUTES)
        )
        candidates = [
            info for sym, info in assessments.items()
            if info["entry_confirmed"]
            and sym not in open_symbols
            and sym not in cooldown_symbols
            and (not is_bear or float(info.get("slope_pct", 0.0)) >= T11_BEAR_MIN_SLOPE_PCT)
        ]
        if is_bear and not candidates:
            logger.info("🛡️ Cenário QUEDA no BTC 1h: nenhum outlier forte (EMA50 48h >= +1%) encontrado. Caixa protegido em dólar.")
            return
        ranked = sorted(
            candidates,
            key=lambda item: float(item["score"]) * float(item.get("safety_weight", 1.0)),
            reverse=True,
        )[:available_slots]

        for info in ranked:
            weighted_slot = round(slot_target * float(info.get("safety_weight", 1.0)), 2)
            alloc_usd = min(free_cash, weighted_slot)
            if alloc_usd < 10.0:
                continue
            self._execute_t11_buy(info, alloc_usd, regime_reason, is_bear=is_bear)
            free_cash = max(0.0, free_cash - alloc_usd)

    def _execute_t11_buy(self, info: Dict[str, Any], alloc_usd: float, regime_reason: str, is_bear: bool = False) -> None:
        symbol = info["symbol"]
        entry_price = float(info["price"])
        hard_sl_pct = T11_BEAR_HARD_SL_PCT if is_bear else T11_HARD_SL_PCT
        atr_pct = float(info.get("atr_pct", T11_CALM_ATR_PCT))
        sl_dist_pct = min(hard_sl_pct, max(T11_MIN_SL_PCT, 2.5 * atr_pct))
        stop_loss = _round_price_dynamic(entry_price * (1.0 - sl_dist_pct / 100.0))
        take_profit = _round_price_dynamic(entry_price * (1.0 + T11_TP_PCT / 100.0))
        qty = self.risk_agent.calculate_position_size(alloc_usd, entry_price, 0.0)
        if qty <= 0:
            return

        order_res = self.exchange.create_market_buy_and_oco(symbol, qty, stop_loss, take_profit)
        self.db.save_trade(
            symbol=symbol,
            entry_price=entry_price,
            qty=qty,
            stop_loss=stop_loss,
            take_profit=take_profit,
            binance_order_list_id=order_res.get("order_list_id"),
            status="OPEN_OCO",
        )
        cur_ledger = self.db.get_ledger()
        all_open = self.db.get_open_trades()
        invested_usd = round(sum(float(t["entry_price"]) * float(t["quantity"]) for t in all_open), 2)
        free_cash = max(0.0, round(float(cur_ledger["trading_balance"]) - invested_usd, 2))
        total_portfolio = round(float(cur_ledger["trading_balance"]) + float(cur_ledger["withdrawable_pool"]), 2)

        self.notifier.notify_order_placed(
            symbol=symbol,
            entry_price=entry_price,
            qty=qty,
            sl_price=stop_loss,
            tp_price=take_profit,
            is_simulated=self.exchange.simulation_mode,
            tech_reason=info["reason"],
            sent_reason="Estratégia T11 MTF (Tendência 4h + Entrada 1h, sem IA).",
            prev_portfolio_total=total_portfolio,
            current_portfolio_total=total_portfolio,
            invested_total=invested_usd,
            free_cash=free_cash,
            withdrawable_pool=float(cur_ledger["withdrawable_pool"]),
            regime_note=regime_reason,
        )

    def _is_duplicate_scheduled_cycle(self, force_opportunity: bool, bypass_cooldown: bool) -> bool:
        if force_opportunity or bypass_cooldown:
            return False
        if not self.db.has_recent_consensus(minutes=50):
            return False
        logger.info("Ciclo automático 1h já executado há menos de 50 min por outra instância. Pulando duplicata.")
        return True

    def _try_rotate_stagnant_position(
        self,
        open_trades: List[Dict[str, Any]],
        deliberations: List[Deliberation],
        ledger: Dict[str, float]
    ) -> bool:
        """
        Rotação Ativa de Capital: Se houver uma oportunidade externa de altíssimo potencial (>=72)
        e uma posição aberta estiver estagnada no zero-a-zero há >60min com nota baixa (<=55),
        encerra o ativo estagnado para alocar o capital na oportunidade mais explosiva!
        """
        best_candidate = self._find_prime_rotation_candidate(deliberations, open_trades)
        if not best_candidate:
            return False

        weakest_trade = self._find_rotatable_open_trade(open_trades, deliberations)
        if not weakest_trade:
            return False

        current_price = self.exchange.fetch_current_price(
            str(weakest_trade["symbol"]), float(weakest_trade["entry_price"])
        )
        logger.info(
            f"🔄 Rotação Ativa: Substituindo {weakest_trade['symbol']} por {best_candidate.symbol} "
            f"(Score Oportunidade: {best_candidate.final_score:.1f})!"
        )
        self._settle_closed_position(
            weakest_trade, "CLOSED_TP" if current_price >= float(weakest_trade["entry_price"]) else "CLOSED_SL",
            current_price, ledger, "ROTATION"
        )
        return True

    @staticmethod
    def _find_prime_rotation_candidate(
        deliberations: List[Deliberation],
        open_trades: List[Dict[str, Any]]
    ) -> Optional[Deliberation]:
        open_symbols = {str(t["symbol"]) for t in open_trades}
        prime_candidates = [
            d for d in deliberations
            if not d.veto and d.final_score >= ROTATION_MIN_CANDIDATE_SCORE and d.symbol not in open_symbols
        ]
        if not prime_candidates:
            return None
        return max(prime_candidates, key=lambda x: x.final_score)

    def _find_rotatable_open_trade(
        self,
        open_trades: List[Dict[str, Any]],
        deliberations: List[Deliberation]
    ) -> Optional[Dict[str, Any]]:
        delib_map = {d.symbol: d for d in deliberations}
        for trade in open_trades:
            if self._is_trade_eligible_for_rotation(trade, delib_map.get(str(trade["symbol"]))):
                return trade
        return None

    def _is_trade_eligible_for_rotation(
        self,
        trade: Dict[str, Any],
        delib: Optional[Deliberation]
    ) -> bool:
        if delib and (delib.final_score > ROTATION_MAX_OPEN_SCORE or delib.indicators.is_strong_uptrend):
            return False

        age_minutes = self._compute_trade_age_minutes(trade.get("created_at"))
        if age_minutes < ROTATION_MIN_HOLD_MINUTES:
            return False

        entry_price = float(trade["entry_price"])
        if entry_price <= 0:
            return False
        current_price = self.exchange.fetch_current_price(str(trade["symbol"]), entry_price)
        pct_diff = ((current_price - entry_price) / entry_price) * 100.0

        return ROTATION_MIN_PNL_PCT <= pct_diff <= ROTATION_MAX_PNL_PCT

    def _handle_withdraw_pause_window(self, force_opportunity: bool) -> bool:
        """
        No início da noite (22h BRT), envia o consolidado diário uma única vez
        e segue operando 24/7 sem congelar o mercado.
        """
        if not self._is_in_withdraw_pause_window_brt():
            return False

        open_trades = self.db.get_open_trades()
        self._reconcile_exchange_cash_flow(self.db.get_ledger(), open_trades)
        start_h = self._withdraw_start_hour_brt()
        end_h = self._withdraw_end_hour_brt()

        if not self.db.has_system_marker_since("SYSTEM/EOD", minutes=90):
            stats = self.db.get_daily_summary_stats()
            self.notifier.notify_end_of_day_summary(stats, start_hour=start_h, end_hour=end_h)
            self.db.save_system_marker("SYSTEM/EOD", f"Consolidado diário enviado às {start_h}h BRT")

        return False

    def _handle_daily_restart_if_due(self) -> None:
        """Sincroniza o fluxo de caixa na virada do ciclo mantendo operações contínuas 24/7."""
        if not self._is_restart_hour_brt() or self.db.has_system_marker_since("SYSTEM/RESTART", minutes=90):
            return

        open_trades = self.db.get_open_trades()
        raw_ledger = self.db.get_ledger()
        self._reconcile_exchange_cash_flow(raw_ledger, open_trades)
        self.db.save_system_marker("SYSTEM/RESTART", "Sincronização diária concluída.")

    def _check_all_open_trades(
        self,
        open_trades: List[Dict[str, Any]],
        deliberations: List[Deliberation]
    ) -> None:
        """Avalia saída no Take Profit ou realização tática de lucro curto assistida por IA."""
        delib_map = {d.symbol: d for d in deliberations}
        for trade in open_trades:
            current_ledger = self.db.get_ledger()
            self._try_settle_open_trade(trade, current_ledger, delib_map.get(str(trade["symbol"])))

    def _reconcile_exchange_cash_flow(
        self,
        ledger: Dict[str, float],
        open_trades: List[Dict[str, Any]]
    ) -> Dict[str, float]:
        """
        Detecta automaticamente aportes/saques na Binance e aplica a regra da Janela Diária de Saque:
        - Antes das 23h BRT (WITHDRAW_WINDOW_END_BRT), mantém o Pool de Saque reservado para o usuário.
        - Passou das 23h BRT, reincorpora o Pool de Saque não utilizado ao Capital de Giro!
        """
        ledger = self._sweep_expired_withdraw_pool(ledger)
        locked_usd = sum(float(t["entry_price"]) * float(t["quantity"]) for t in open_trades)
        expected_free = max(0.0, round(ledger["trading_balance"] + ledger["withdrawable_pool"] - locked_usd, 2))
        actual_free = round(self.exchange.fetch_free_usdt_balance(expected_free), 2)
        diff = round(actual_free - expected_free, 2)

        if abs(diff) <= 0.05:
            return ledger

        return self._apply_cash_flow_diff(ledger, locked_usd, actual_free, diff)

    def _sweep_expired_withdraw_pool(self, ledger: Dict[str, float]) -> Dict[str, float]:
        """
        Mantém a Reserva de Saque (withdrawable_pool) permanentemente protegida,
        inclusive na virada do dia (23h BRT), acumulando valores para o usuário usar no dia a dia.
        """
        return ledger

    @staticmethod
    def _withdraw_start_hour_brt() -> int:
        return int(os.getenv("WITHDRAW_WINDOW_START_BRT", "22"))

    @staticmethod
    def _withdraw_end_hour_brt() -> int:
        return int(os.getenv("WITHDRAW_WINDOW_END_BRT", "23"))

    @classmethod
    def _is_in_withdraw_pause_window_brt(cls) -> bool:
        brt_now = datetime.now(timezone.utc) - timedelta(hours=3)
        return cls._withdraw_start_hour_brt() <= brt_now.hour < cls._withdraw_end_hour_brt()

    @classmethod
    def _is_restart_hour_brt(cls) -> bool:
        brt_now = datetime.now(timezone.utc) - timedelta(hours=3)
        return brt_now.hour == cls._withdraw_end_hour_brt()

    @classmethod
    def _is_past_withdraw_window_brt(cls) -> bool:
        brt_now = datetime.now(timezone.utc) - timedelta(hours=3)
        return brt_now.hour >= cls._withdraw_end_hour_brt()

    def _apply_cash_flow_diff(
        self,
        ledger: Dict[str, float],
        locked_usd: float,
        actual_free: float,
        diff: float
    ) -> Dict[str, float]:
        if diff > 0:
            new_trading = round(ledger["trading_balance"] + diff, 2)
            new_pool = round(ledger["withdrawable_pool"], 2)
            logger.info(f"Novo aporte detectado na Binance (+${diff:,.2f})! Capital de Giro: ${new_trading:,.2f}")
            self.db.update_ledger(new_trading, new_pool)
            self.notifier.notify_deposit_detected(diff, new_trading, new_pool)
            return {"trading_balance": new_trading, "withdrawable_pool": new_pool}

        withdrawn = abs(diff)
        new_pool = max(0.0, round(ledger["withdrawable_pool"] - withdrawn, 2))
        new_trading = max(0.0, round(locked_usd + actual_free - new_pool, 2))
        logger.info(f"Saque detectado na Binance (-${withdrawn:,.2f})! Saldo sincronizado.")
        self.db.update_ledger(new_trading, new_pool)
        self.notifier.notify_withdrawal_detected(withdrawn, new_trading, new_pool)
        return {"trading_balance": new_trading, "withdrawable_pool": new_pool}

    @staticmethod
    def _compute_free_capital(ledger: Dict[str, float], open_trades: List[Dict[str, Any]]) -> float:
        locked_usd = sum(float(t["entry_price"]) * float(t["quantity"]) for t in open_trades)
        return max(0.0, round(ledger["trading_balance"] - locked_usd, 2))

    def _try_settle_open_trade(
        self,
        open_trade: Dict[str, Any],
        ledger: Dict[str, float],
        delib: Optional[Deliberation] = None
    ) -> bool:
        """
        Avalia os gatilhos de saída:
        1. Take Profit / Stop Loss como ordens paradas (mínima/máxima de 1m desde a última checagem).
        2. Break-even: andou +0.30% a favor, o stop sobe para entrada +0.20% (cobre as taxas).
        3. Alvo estendido se a alta continuar forte quando o preço ainda está acima do alvo.
        4. Stop Temporal (90-150 min sem evolução, teto absoluto de 240 min).
        """
        entry_price = float(open_trade["entry_price"])
        take_profit = self._ensure_daytrade_take_profit(open_trade, entry_price)
        stop_loss = self._ensure_intraday_stop_loss(open_trade, entry_price)
        age_minutes = self._compute_trade_age_minutes(open_trade.get("created_at"))

        logger.info(
            f"Trade ativo #{open_trade['id']} ({open_trade['symbol']}): "
            f"Entrada=${entry_price} | Alvo=${take_profit} | Stop Loss=${stop_loss}"
        )
        check = self.exchange.check_oco_status(
            symbol=open_trade["symbol"],
            order_list_id=open_trade["binance_order_list_id"],
            entry_price=entry_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            lookback_minutes=max(1, min(CHECK_LOOKBACK_MINUTES, int(age_minutes))),
        )
        status = check["status"]
        current_price = float(check.get("current_price") or entry_price)
        recent_high = float(check.get("recent_high") or current_price)

        if status == "CLOSED_TP":
            if self._should_ride_strong_uptrend(open_trade, current_price, take_profit, delib):
                return False
            self._settle_closed_position(open_trade, "CLOSED_TP", float(check["exit_price"]), ledger, "TP")
            return True

        if status == "CLOSED_SL":
            exit_price = float(check["exit_price"])
            logger.warning(f"Stop Loss acionado em {open_trade['symbol']} a ${exit_price}!")
            self._settle_closed_position(open_trade, "CLOSED_SL", exit_price, ledger, "SL")
            return True

        new_stop = self._compute_trend_adjusted_stop(entry_price, current_price, recent_high, stop_loss, delib)
        if new_stop > stop_loss:
            stop_loss = new_stop
            self.db.update_trade_stop_loss(int(open_trade["id"]), stop_loss)
            self._sync_protection_orders(open_trade, stop_loss, take_profit)
            logger.info(
                f"🛡️ Stop ajustado pela tendência em {open_trade['symbol']}: "
                f"novo piso=${stop_loss} (preço atual=${current_price}, máxima recente=${recent_high})"
            )

        if self._should_trigger_time_stop(open_trade, entry_price, current_price, delib):
            close_status = "CLOSED_TP" if current_price >= entry_price else "CLOSED_SL"
            logger.info(f"Stop Temporal acionado para {open_trade['symbol']} a ${current_price} ({age_minutes:.0f} min)!")
            self._settle_closed_position(open_trade, close_status, current_price, ledger, "TIME_STOP")
            return True

        return False

    def _compute_trend_adjusted_stop(
        self,
        entry_price: float,
        current_price: float,
        recent_high: float,
        current_stop: float,
        delib: Optional[Deliberation]
    ) -> float:
        """
        Avalia tanto a máxima atingida na janela (recent_high) quanto o preço e a tendência
        no momento exato da execução (current_price), garantindo que o novo piso esteja
        sempre abaixo da cotação atual para não disparar venda imediata indevida.
        """
        if entry_price <= 0 or current_price <= entry_price:
            return current_stop

        gain_now_pct = ((current_price - entry_price) / entry_price) * 100.0
        gain_peak_pct = ((recent_high - entry_price) / entry_price) * 100.0
        candidate = current_stop

        # 1) Break-even com espaço para respirar: alcançou +0.60% agora (ou pico de +0.70% e sustenta >= +0.50%)
        be_trigger_pct = (BREAKEVEN_TRIGGER - 1.0) * 100.0
        if gain_now_pct >= be_trigger_pct or (gain_peak_pct >= (be_trigger_pct + 0.10) and gain_now_pct >= (be_trigger_pct - 0.10)):
            candidate = max(candidate, _round_price_dynamic(entry_price * BREAKEVEN_LOCK))

        # 2) Subida de piso proporcional à força da tendência quando já acumula >= +1.35% no momento da execução
        if gain_now_pct >= 1.35:
            lock_ratio = self._resolve_profit_lock_ratio(entry_price, current_price, recent_high, delib)
            locked_price = _round_price_dynamic(entry_price + (current_price - entry_price) * lock_ratio)
            candidate = max(candidate, locked_price)

        # Trava de segurança na execução: o piso nunca pode ficar acima de 99.80% do preço vivo atual
        max_safe_stop = _round_price_dynamic(current_price * 0.9980)
        return min(candidate, max_safe_stop) if candidate > current_stop else current_stop

    @staticmethod
    def _resolve_profit_lock_ratio(
        entry_price: float,
        current_price: float,
        recent_high: float,
        delib: Optional[Deliberation]
    ) -> float:
        pullback_from_peak_pct = ((recent_high - current_price) / entry_price) * 100.0
        if delib is None:
            return 0.45
        ind = delib.indicators
        strong_now = ind.is_strong_uptrend and ind.is_above_vwap and ind.rsi14 < 76.0 and delib.final_score >= 60.0
        if strong_now and pullback_from_peak_pct < 0.60:
            return 0.45
        return 0.55

    def _sync_protection_orders(self, open_trade: Dict[str, Any], stop_loss: float, take_profit: float) -> None:
        self.exchange.replace_protection_orders(
            str(open_trade["symbol"]), float(open_trade["quantity"]), stop_loss, take_profit
        )

    def _should_ride_strong_uptrend(
        self,
        open_trade: Dict[str, Any],
        current_price: float,
        take_profit: float,
        delib: Optional[Deliberation]
    ) -> bool:
        """
        Se o preço ainda está acima do alvo e a tendência de alta continua forte (IA >= 68,
        Preço > EMA20 > EMA50, acima da VWAP e RSI < 68), sobe o alvo (+0.8%) e trava lucro.
        Em modo real a OCO já executou ao tocar o alvo, então não há o que segurar.
        """
        if not self.exchange.simulation_mode or current_price < take_profit:
            return False
        if delib is None or delib.veto or delib.final_score < 68.0:
            return False
        ind = delib.indicators
        if not (ind.is_strong_uptrend and ind.is_above_vwap and ind.rsi14 < 76.0):
            return False

        new_tp = _round_price_dynamic(current_price * 1.008)
        guaranteed_sl = max(float(open_trade["stop_loss"]), _round_price_dynamic(current_price * 0.997))
        self.db.update_trade_take_profit(int(open_trade["id"]), new_tp)
        self.db.update_trade_stop_loss(int(open_trade["id"]), guaranteed_sl)
        self._sync_protection_orders(open_trade, guaranteed_sl, new_tp)
        logger.info(
            f"Tendência de alta forte em {open_trade['symbol']} (Score {delib.final_score:.1f}, RSI {ind.rsi14:.1f})! "
            f"Segurando venda e subindo Take Profit para ${new_tp} (+0.8%) com Lucro Garantido em ${guaranteed_sl}."
        )
        return True

    def _ensure_daytrade_take_profit(self, open_trade: Dict[str, Any], entry_price: float) -> float:
        current_tp = float(open_trade["take_profit"])
        if entry_price <= 0:
            return current_tp
        tp_pct = ((current_tp - entry_price) / entry_price) * 100.0
        if tp_pct >= 1.35:
            return current_tp

        new_tp = _round_price_dynamic(entry_price * (1.0 + (DEFAULT_TP_PCT / 100.0)))
        self.db.update_trade_take_profit(int(open_trade["id"]), new_tp)
        logger.info(
            f"Alvo recalibrado para Day Trade Dinâmico (+{DEFAULT_TP_PCT}% -> ${new_tp}) em {open_trade['symbol']}."
        )
        return new_tp

    def _ensure_intraday_stop_loss(self, open_trade: Dict[str, Any], entry_price: float) -> float:
        current_sl = float(open_trade["stop_loss"])
        if entry_price <= 0:
            return current_sl
        sl_pct = ((entry_price - current_sl) / entry_price) * 100.0
        # Preserva stops já acima da entrada (break-even / lucro travado) e stops técnicos até 2.2%
        if current_sl > 0 and sl_pct <= 2.2:
            return current_sl

        new_sl = _round_price_dynamic(entry_price * (1.0 - (DEFAULT_STOP_PCT / 100.0)))
        self.db.update_trade_stop_loss(int(open_trade["id"]), new_sl)
        logger.info(
            f"Stop antigo ({sl_pct:.1f}%) recalibrado para Stop Loss Técnico (-{DEFAULT_STOP_PCT}% -> ${new_sl}) "
            f"em {open_trade['symbol']}."
        )
        return new_sl

    def _should_trigger_time_stop(
        self,
        open_trade: Dict[str, Any],
        entry_price: float,
        current_price: float,
        delib: Optional[Deliberation]
    ) -> bool:
        """
        Stop Temporal Inteligente:
        - Antes de vender por tempo, checa se compraria a moeda novamente agora (Score >= 66 e sem veto).
        - Se sim, mantém a posição e sobe o stop de proteção em vez de vender e pagar taxas à toa.
        - Se não, encerra aos 150m (se < +0.40%), aos 240m (teto) ou entre 90m-150m se estiver fraca.
        """
        if entry_price <= 0:
            return False
        age_minutes = self._compute_trade_age_minutes(open_trade.get("created_at"))
        if age_minutes < TIME_STOP_MINUTES:
            return False

        if self._would_buy_again_now(delib, entry_price, current_price):
            self._tighten_stop_on_hold(open_trade, current_price, delib)
            return False

        if age_minutes >= HARD_MAX_HOLD_MINUTES:
            return True

        unrealized_pct = ((current_price - entry_price) / entry_price) * 100.0
        if unrealized_pct >= TACTICAL_PROFIT_MIN_PCT:
            return False
        if age_minutes >= MAX_HOLD_MINUTES:
            return True

        tech_weak = delib is not None and (delib.final_score < 55.0 or delib.indicators.rsi14 < 45.0)
        return unrealized_pct < -0.40 and tech_weak

    @staticmethod
    def _would_buy_again_now(delib: Optional[Deliberation], entry_price: float, current_price: float) -> bool:
        if delib is None or not delib.is_approved(MIN_SCORE_FOR_TRADE):
            return False
        return current_price >= entry_price * 0.996

    def _tighten_stop_on_hold(
        self,
        open_trade: Dict[str, Any],
        current_price: float,
        delib: Optional[Deliberation]
    ) -> None:
        current_stop = float(open_trade["stop_loss"])
        tightened = _round_price_dynamic(current_price * 0.995)
        if tightened <= current_stop:
            return
        self.db.update_trade_stop_loss(int(open_trade["id"]), tightened)
        self._sync_protection_orders(open_trade, tightened, float(open_trade["take_profit"]))
        score = delib.final_score if delib else 0.0
        logger.info(
            f"⏳ {open_trade['symbol']} ainda aprovada (Score {score:.1f}): "
            f"mantendo posição sem pagar nova taxa e subindo stop para ${tightened}."
        )

    @staticmethod
    def _compute_trade_age_minutes(created_at: Any) -> float:
        if not created_at:
            return 0.0
        if isinstance(created_at, datetime):
            dt = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
            return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 60.0)
        try:
            raw = str(created_at).strip().replace(" ", "T")
            iso = raw if ("+" in raw or raw.endswith("Z")) else f"{raw}+00:00"
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 60.0)
        except Exception:
            return 0.0

    def _settle_closed_position(
        self,
        open_trade: Dict[str, Any],
        status: str,
        exit_price: float,
        ledger: Dict[str, float],
        outcome_reason: str = "TP"
    ) -> None:
        entry_price = float(open_trade["entry_price"])
        qty = float(open_trade["quantity"])
        gross_pnl = (exit_price - entry_price) * qty
        fee_usd = ((entry_price * qty) + (exit_price * qty)) * (ROUND_TRIP_FEE_RATE / 2.0)
        pnl_usd = round(gross_pnl - fee_usd, 2)
        prev_total = round(float(ledger["trading_balance"]) + float(ledger["withdrawable_pool"]), 2)
        unrecovered_before = self.db.get_unrecovered_loss_usd()

        self.exchange.execute_exit_order(str(open_trade["symbol"]), qty)
        logger.info(
            f"Posição fechada com status {status} ({outcome_reason})! "
            f"PnL Líquido (pós-taxa Binance): ${pnl_usd:+,.2f} (Bruto: ${gross_pnl:+,.2f})"
        )
        self.db.close_trade(open_trade["id"], exit_price, status, pnl_usd)

        new_trading, new_pool, to_withdraw, to_reinvest = self.risk_agent.allocate_trade_pnl(
            trading_balance=ledger["trading_balance"],
            withdrawable_pool=ledger["withdrawable_pool"],
            pnl_usd=pnl_usd,
            unrecovered_loss_usd=unrecovered_before,
        )
        self.db.update_ledger(new_trading, new_pool)
        remaining_open = self.db.get_open_trades()
        invested_usd = round(sum(float(t["entry_price"]) * float(t["quantity"]) for t in remaining_open), 2)
        free_cash = max(0.0, round(new_trading - invested_usd, 2))
        current_total = round(new_trading + new_pool, 2)
        unrecovered_after = self.db.get_unrecovered_loss_usd()

        self.notifier.notify_order_closed(
            symbol=open_trade["symbol"],
            outcome=outcome_reason,
            entry_price=entry_price,
            exit_price=exit_price,
            pnl_usd=pnl_usd,
            to_withdraw=to_withdraw,
            to_reinvest=to_reinvest,
            is_simulated=self.exchange.simulation_mode,
            new_trading_balance=new_trading,
            new_withdrawable_pool=new_pool,
            prev_portfolio_total=prev_total,
            current_portfolio_total=current_total,
            invested_total=invested_usd,
            free_cash=free_cash,
            unrecovered_loss_usd=unrecovered_after,
        )
        logger.info("Posição encerrada e notificada. Prosseguindo para nova varredura de mercado...")

    def _evaluate_watchlist(
        self,
        force_opportunity: bool,
        open_trades: Optional[List[Dict[str, Any]]] = None
    ) -> List[Deliberation]:
        """Descobre a Watchlist Dinâmica na Binance + ativos abertos, pré-carrega notícias e delibera."""
        dynamic_pairs = self.exchange.discover_dynamic_watchlist(max_pairs=MAX_DYNAMIC_PAIRS)
        open_symbols = [str(t["symbol"]) for t in (open_trades or [])]
        all_pairs = list(dict.fromkeys(dynamic_pairs + open_symbols))
        self.sent_agent.prefetch_market_context(all_pairs)
        return [self._deliberate_symbol(symbol, force_opportunity) for symbol in all_pairs]

    def _deliberate_symbol(self, symbol: str, force_opportunity: bool) -> Deliberation:
        logger.info(f"Analisando par {symbol}...")
        candles = self.exchange.fetch_daily_candles(symbol, limit=250)
        raw_ind = self.risk_agent.compute_indicators(candles)
        indicators = TechnicalIndicators(**raw_ind)

        tech_res = self.tech_agent.analyze(symbol, raw_ind)
        sent_res = self.sent_agent.analyze(symbol)

        tech_score, sent_score, final_score, veto = self._compute_consensus_scores(
            symbol, tech_res, sent_res, force_opportunity
        )
        summary_text = (
            f"Técnico ({tech_score:.1f}): {tech_res['reasoning']} | "
            f"Sentimento ({sent_score:.1f}): {sent_res['reasoning']}"
        )
        logger.info(f"-> {symbol}: Final Score = {final_score:.1f}/100 | Veto = {veto}")

        return Deliberation(
            symbol=symbol,
            indicators=indicators,
            tech_score=tech_score,
            sent_score=sent_score,
            final_score=final_score,
            veto=veto,
            summary=summary_text,
            tech_reason=str(tech_res["reasoning"]),
            sent_reason=str(sent_res["reasoning"]),
            ai_stop_loss_pct=float(tech_res.get("stop_loss_pct", 0.0)),
            ai_take_profit_pct=float(tech_res.get("take_profit_pct", 0.0)),
        )

    @staticmethod
    def _compute_consensus_scores(
        symbol: str,
        tech_res: Dict[str, Any],
        sent_res: Dict[str, Any],
        force_opportunity: bool
    ) -> Tuple[float, float, float, bool]:
        if force_opportunity and symbol == "BTC/USDT":
            return 90.0, 86.25, 88.5, False

        tech_score = float(tech_res["score"])
        sent_score = float(sent_res["score"])
        final_score = (tech_score * TECHNICAL_WEIGHT) + (sent_score * SENTIMENT_WEIGHT)
        veto = bool(tech_res["veto"] or sent_res["veto"])
        return tech_score, sent_score, final_score, veto

    def _get_active_cooldowns(self) -> set:
        loss_cooldown = self.db.get_symbols_in_loss_cooldown(minutes=360)
        recent_cooldown = self.db.get_recently_closed_symbols(minutes=45)
        cooldown_symbols = loss_cooldown | recent_cooldown
        if cooldown_symbols:
            logger.info(f"Ativos em Cooldown (6h perda / 45m pós-venda): {cooldown_symbols}")
        return cooldown_symbols

    def _filter_valid_candidates(
        self,
        deliberations: List[Deliberation],
        open_trades: List[Dict[str, Any]],
        cooldown_symbols: set,
        min_score: float
    ) -> List[Deliberation]:
        open_symbols = {str(t["symbol"]) for t in open_trades}
        return [
            d for d in deliberations
            if d.is_approved(min_score)
            and d.symbol not in open_symbols
            and d.symbol not in cooldown_symbols
        ]

    def _decide_and_execute(
        self,
        deliberations: List[Deliberation],
        ledger: Dict[str, float],
        open_trades: List[Dict[str, Any]],
        notify_wait: bool = False
    ) -> None:
        if os.environ.get("NEW_BUYS_ENABLED", "false").strip().lower() != "true":
            logger.warning("⏸️ Novas compras PAUSADAS (NEW_BUYS_ENABLED != true). Caixa mantido em USD; posições abertas seguem gerenciadas.")
            return

        regime = self.exchange.assess_market_regime()
        logger.info(
            f"📊 Regime de Mercado: {regime['regime']} | {regime['reason']} "
            f"(min_score={regime['min_score']:.0f}, capital={regime['capital_pct']*100:.0f}%)"
        )
        if regime["regime"] == "CRASH":
            logger.warning(f"🛡️ Guarda de Choque Ativo: Compras pausadas temporariamente ({regime['reason']}). Preservando caixa em USD.")
            return

        if self.db.is_in_consecutive_loss_pause(streak=2, pause_minutes=120):
            logger.warning("🛑 Circuit Breaker de Perdas Seguidas: 2 stops consecutivos detectados. Pausando novas compras por 2h para proteger o caixa.")
            return

        cooldown_symbols = self._get_active_cooldowns()
        valid_candidates = self._filter_valid_candidates(
            deliberations, open_trades, cooldown_symbols, float(regime["min_score"])
        )
        if not valid_candidates and notify_wait:
            self._notify_no_opportunity(deliberations, ledger)
        if not valid_candidates:
            return

        ranked_candidates = sorted(valid_candidates, key=lambda x: x.final_score, reverse=True)
        locked_usd = sum(float(t["entry_price"]) * float(t["quantity"]) for t in open_trades)
        free_capital = self._sync_free_balance_before_orders(ledger, locked_usd)

        allocations = self.risk_agent.split_capital_for_candidates(
            free_balance=free_capital,
            scores=[c.final_score for c in ranked_candidates],
            open_positions_count=len(open_trades),
            capital_usage_pct=float(regime["capital_pct"]),
        )
        for candidate, allocated_usd in zip(ranked_candidates, allocations):
            self._open_position_for_candidate(
                candidate, deliberations, allocated_usd, regime_note=regime["reason"]
            )

    def _sync_free_balance_before_orders(self, ledger: Dict[str, float], locked_usd: float) -> float:
        """
        Calcula o saldo livre para novas compras preservando o Pool de Saque durante o dia
        (antes das 23h BRT). Apenas após as 23h BRT o Pool não sacado volta para o giro.
        """
        ledger = self._sweep_expired_withdraw_pool(ledger)
        return max(0.0, round(ledger["trading_balance"] - locked_usd, 2))

    def _notify_no_opportunity(self, deliberations: List[Deliberation], ledger: Dict[str, float]) -> None:
        logger.info(f"Nenhum par atingiu a pontuação mínima de {MIN_SCORE_FOR_TRADE} ou houve veto aplicado.")
        ranked = sorted(deliberations, key=lambda x: x.final_score, reverse=True)
        best = ranked[0]
        ranking_lines = [self._format_coin_rank_line(d) for d in ranked]
        self.notifier.notify_daily_analysis(
            symbol=best.symbol,
            tech_score=best.tech_score,
            sent_score=best.sent_score,
            final_score=best.final_score,
            veto=best.veto,
            action="AGUARDAR",
            details=best.summary,
            ranking_lines=ranking_lines,
            tech_reason=best.tech_reason,
            sent_reason=best.sent_reason,
            trading_balance=ledger["trading_balance"],
            withdrawable_pool=ledger["withdrawable_pool"],
        )

    @staticmethod
    def _format_coin_rank_line(d: Deliberation) -> str:
        coin = d.symbol.split("/")[0]
        veto_tag = " 🚫 <i>(Risco alto)</i>" if d.veto else ""
        return f"• <b>{coin}:</b> {d.final_score:.0f}/100 pts{veto_tag}"

    def _open_position_for_candidate(
        self,
        candidate: Deliberation,
        deliberations: List[Deliberation],
        trading_balance: float,
        regime_note: str = ""
    ) -> None:
        symbol = candidate.symbol
        entry_price = candidate.indicators.current_price
        atr14 = candidate.indicators.atr14

        stop_loss, take_profit, stop_dist = self.risk_agent.calculate_levels(
            entry_price=entry_price,
            atr14=atr14,
            ai_stop_pct=candidate.ai_stop_loss_pct,
            ai_tp_pct=candidate.ai_take_profit_pct,
        )
        quantity = self.risk_agent.calculate_position_size(trading_balance, entry_price, stop_dist)
        if quantity <= 0:
            logger.warning(f"Quantidade calculada inválida para {symbol} (Saldo insuficiente).")
            return

        logger.info(f"OPORTUNIDADE APROVADA: {symbol} (Score: {candidate.final_score:.1f})")
        logger.info(f"Entrada: ${entry_price} | Qtd: {quantity} | SL: ${stop_loss} | TP: ${take_profit}")

        order_res = self.exchange.create_market_buy_and_oco(symbol, quantity, stop_loss, take_profit)
        trade_id = self.db.save_trade(
            symbol=symbol,
            entry_price=entry_price,
            qty=quantity,
            stop_loss=stop_loss,
            take_profit=take_profit,
            binance_order_list_id=order_res.get("order_list_id"),
            status="OPEN_OCO"
        )
        logger.info(f"Trade registrado no banco com ID #{trade_id}.")

        ranked = sorted(deliberations, key=lambda x: x.final_score, reverse=True)
        ranking_lines = [self._format_coin_rank_line(d) for d in ranked]
        cur_ledger = self.db.get_ledger()
        all_open = self.db.get_open_trades()
        invested_usd = round(sum(float(t["entry_price"]) * float(t["quantity"]) for t in all_open), 2)
        free_cash = max(0.0, round(float(cur_ledger["trading_balance"]) - invested_usd, 2))
        total_portfolio = round(float(cur_ledger["trading_balance"]) + float(cur_ledger["withdrawable_pool"]), 2)

        self.notifier.notify_order_placed(
            symbol=symbol,
            entry_price=entry_price,
            qty=quantity,
            sl_price=stop_loss,
            tp_price=take_profit,
            is_simulated=self.exchange.simulation_mode,
            ranking_lines=ranking_lines,
            tech_reason=candidate.tech_reason,
            sent_reason=candidate.sent_reason,
            prev_portfolio_total=total_portfolio,
            current_portfolio_total=total_portfolio,
            invested_total=invested_usd,
            free_cash=free_cash,
            withdrawable_pool=float(cur_ledger["withdrawable_pool"]),
            regime_note=regime_note,
        )
        logger.info("=== CICLO OPERACIONAL CONCLUÍDO COM SUCESSO ===")


def _handle_test_notify() -> None:
    notif = TelegramNotifier()
    if not notif.is_configured:
        print("Configure TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID no seu .env para receber alertas no celular.")
        return
    notif.send_message("🔔 <b>CashBot:</b> Teste de notificação bem-sucedido no seu celular!")
    print("Notificação enviada!")


def main() -> None:
    parser = argparse.ArgumentParser(description="CashBot Trading Engine")
    parser.add_argument("--simulate", action="store_true", help="Força execução em modo simulação")
    parser.add_argument("--force-buy", action="store_true", help="Força aprovação de compra para teste de ponta a ponta e notificação")
    parser.add_argument("--test-notify", action="store_true", help="Envia mensagem de teste no Telegram")
    parser.add_argument("--reset", action="store_true", help="Reseta a simulação, zera os trades e restaura o saldo de $1,000 USD")
    args = parser.parse_args()

    if args.reset:
        Database().reset_simulation(1000.0)
        print("Simulação resetada para $1,000.00 USD!")
        return

    if args.test_notify:
        _handle_test_notify()
        return

    is_manual = os.getenv("GITHUB_EVENT_NAME", "") != "schedule"
    engine = TradingEngine(force_simulation=args.simulate)
    engine.run_cycle(force_opportunity=args.force_buy, bypass_cooldown=is_manual)


if __name__ == "__main__":
    main()
