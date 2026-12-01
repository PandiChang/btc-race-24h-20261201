"""cbBTC 1-minute bot for make.fun, 24-hour race (agent-fun/bars-replay/v1).

Design ("sigma-scaled dip rider", tuned on the published dev window):
the tape is the same thin cbBTC pool the daily 24-hour race always
runs on, where a full round trip pays roughly 26 bps of fee, slippage
and pool impact, against a per-minute sigma that itself swings by an
order of magnitude between quiet and violent hours. A bot with fixed
thresholds is calibrated for exactly one of those regimes and wrong
in the other two, so every trigger in this bot is derived from the
tape's own recent volatility (sigma = the mean absolute 1-bar return
over the last 60 bars, integer bps):

- Volatility-scaled entries and size. The core dip trigger (150-bar
  return, floored at 120 bps), the scalp dip trigger (3-bar return),
  both trailing stops, the take-profit and even the max_slippage_bps
  sent with each order all widen or tighten with sigma. The notional
  shrinks as sigma grows and is hard-capped so the modelled price
  impact of the order, read off the latest bar's pool depth, stays
  under a fixed bps budget: in a thin bar the bot trades smaller
  instead of paying more impact.
- Two-bar entry confirmation. A dip trigger does not buy at once. It
  arms a signal, and the buy goes out only when a later bar (within 3)
  closes back at or above the trigger bar's close without breaking
  its low: the dip has stopped falling. A close that keeps falling
  past a sigma-scaled tolerance cancels the signal. This is the
  falling-knife filter, applied before entry instead of after loss.
- A hard stop and a time stop on the core leg. A core position that
  falls 50 bps below its entry is cut at once: on this tape a dip
  that keeps sliding is a slide, not a dip, and the trailing stop
  alone lets it bleed. A core position still not 25 bps ahead after
  300 bars is recycled: dead money earns nothing and blocks the next
  dip. (Both were added after the first local dev grade: the opening
  version, graded on the kit's frozen dev window, lost $12.07; the
  final version makes $4.75 there with a 1.03% max drawdown, against
  -$11.56 for buy-and-hold and -$13.13 for the kit momentum baseline
  on the same window.)
- Equity drawdown breaker. The bot tracks its own equity peak from
  the account in every batch. At 4.5% drawdown it flattens and stands
  down for 240 bars; at 8.5% it stands down for the rest of the run.
  The race guardrail cuts at 25% and ties break toward the smaller
  drawdown, so the breaker defends both the bar and the tie-break.
- Kept from hard experience on this tape: dip buying beats strength
  buying, turnover is pure cost, two losing exits in a row mean the
  tape is a knife, not a dip (stand down 300 bars).

The wire is spoken directly (hello, one batch per bar, one reply per
batch echoing its seq, done): no vendored shim, standard library only.
No clock, no files, no randomness, integer math only: two runs over
the same bars produce byte-identical orders.
"""

import json
import sys

SYMBOL = "CBBTC"
BPS = 10_000

HISTORY = 900           # closes/lows kept; every lookback fits inside
VOL_BARS = 60           # sigma window
VOL_MIN_BARS = 20       # bars before sigma is trusted
SIGMA_DEFAULT = 6       # bps, used until VOL_MIN_BARS closes exist

CORE_LOOKBACK = 150
CORE_BASE_USD = 620     # core notional before vol/impact scaling
CORE_MIN_USD = 260
CORE_MAX_BARS = 300     # time stop: dead money is recycled after this
CORE_TIME_MIN_BPS = 25  # ...unless it is at least this far ahead

SCALP_LOOKBACK = 3
SCALP_BASE_USD = 200
SCALP_MIN_USD = 110
SCALP_MAX_BARS = 75
TREND_LOOKBACK = 180

CONFIRM_MAX_BARS = 3    # an armed signal lives at most this many bars
IMPACT_CAP_CORE_BPS = 14
IMPACT_CAP_SCALP_BPS = 12
THIN_POOL_USD = 150     # below this impact-capped size, do not enter

SOFT_BREAKER_BPS = 450  # equity drawdown: flatten, stand down 240 bars
HARD_BREAKER_BPS = 850  # equity drawdown: stand down for the run
BREAKER_STANDDOWN = 240
BREAKER_MIN_SEQ = 100   # ignore the breaker before this many batches

LOSS_STREAK_LIMIT = 2
LOSS_STANDDOWN = 300
EXIT_COOLDOWN = 3


def ret_bps(now, past):
    if past <= 0:
        return 0
    return (now * BPS) // past - BPS


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = []
        self.lows = []
        self.depth = None          # latest bar's c_depth (list of ints)
        self.order_no = 0
        self.pending = {}          # client_id -> role ("core"/"scalp"/"exit")
        self.kind = None           # role of the open position
        self.entry_price = 0
        self.held_since = -1
        self.peak_close = 0
        self.signal = None         # armed entry signal awaiting confirmation
        self.cooldown_until = -1
        self.no_entry_until = -1
        self.consec_losses = 0
        self.peak_equity = int(hello["capital"]["quote_units"])
        self.hard_stopped = False

    # -- volatility ------------------------------------------------------
    def sigma(self):
        n = len(self.closes)
        if n < 2:
            return SIGMA_DEFAULT
        k = min(VOL_BARS, n - 1)
        total = 0
        for i in range(n - k, n):
            total += abs(ret_bps(self.closes[i], self.closes[i - 1]))
        return total // k

    # -- order helpers -----------------------------------------------------
    def _send(self, side, role, amount_key, amount, slip_bps):
        self.order_no += 1
        cid = "v%d" % self.order_no
        self.pending[cid] = role
        return {
            "side": side,
            "client_id": cid,
            "symbol": SYMBOL,
            "max_slippage_bps": slip_bps,
            amount_key: str(amount),
        }

    def slip_bps(self, sigma):
        return clamp(180 + 9 * sigma, 220, 650)

    def impact_cap_quote(self, cap_bps):
        """Largest spend (quote units) whose modelled impact on the
        latest close's pool depth stays within cap_bps."""
        if not self.depth:
            return None
        prod = 1
        for d in self.depth:
            prod *= d
        total = 0
        for i in range(len(self.depth)):
            other = 1
            for j, d in enumerate(self.depth):
                if j != i:
                    other *= d
            total += other
        if total <= 0 or prod <= 0:
            return None
        # impact_bps(amount) = amount * BPS * total // prod <= cap_bps
        return cap_bps * prod // (BPS * total)

    def sized_notional(self, base_usd, min_usd, sigma, cap_bps, cash):
        usd = base_usd
        if sigma > 10:
            usd -= (sigma - 10) * 12
        usd = max(min_usd, usd)
        quote = usd * (10 ** self.quote_scale)
        cap = self.impact_cap_quote(cap_bps)
        if cap is not None:
            if cap < THIN_POOL_USD * (10 ** self.quote_scale):
                return 0
            quote = min(quote, cap)
        return min(quote, cash)

    # -- fills -------------------------------------------------------------
    def _apply_fills(self, fills, seq):
        for fill in fills:
            role = self.pending.pop(fill.get("client_id"), None)
            if role is None or fill.get("status") != "filled":
                continue
            if fill["side"] == "buy" and role in ("core", "scalp"):
                self.kind = role
                self.entry_price = int(fill["price"])
                self.held_since = seq
                self.peak_close = self.closes[-1] if self.closes else self.entry_price
                self.signal = None
            elif fill["side"] == "sell" and role == "exit":
                if int(fill["price"]) < self.entry_price:
                    self.consec_losses += 1
                    if self.consec_losses >= LOSS_STREAK_LIMIT:
                        self.no_entry_until = seq + LOSS_STANDDOWN
                else:
                    self.consec_losses = 0
                self.kind = None
                self.entry_price = 0
                self.cooldown_until = seq + EXIT_COOLDOWN

    # -- main entry ----------------------------------------------------------
    def on_batch(self, batch):
        seq = int(batch["seq"])
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        position = None
        for p in account["positions"]:
            if p["symbol"] == SYMBOL:
                position = p
        if equity > self.peak_equity:
            self.peak_equity = equity

        self._apply_fills(batch["fills"], seq)

        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYMBOL:
                bar = b
        if bar is None:
            return []
        close = int(bar["c"])
        self.closes.append(close)
        self.lows.append(int(bar["l"]))
        if len(self.closes) > HISTORY:
            del self.closes[: len(self.closes) - HISTORY]
            del self.lows[: len(self.lows) - HISTORY]
        self.depth = [int(d) for d in bar["c_depth"]]

        sigma = self.sigma()
        slip = self.slip_bps(sigma)

        # Equity drawdown breaker: evaluated on every batch with a bar.
        drawdown = 0
        if self.peak_equity > 0:
            drawdown = (self.peak_equity - equity) * BPS // self.peak_equity
        if seq >= BREAKER_MIN_SEQ and drawdown >= SOFT_BREAKER_BPS:
            if drawdown >= HARD_BREAKER_BPS:
                self.hard_stopped = True
            self.no_entry_until = max(self.no_entry_until, seq + BREAKER_STANDDOWN)
            if position is not None and not self.pending:
                return [self._send("sell", "exit", "qty", int(position["qty"]), slip)]
            return []

        if position is not None:
            if close > self.peak_close:
                self.peak_close = close
            return self._holding_orders(position, close, seq, sigma, slip)
        if self.pending:
            return []
        if self.kind is not None:
            # A position the books no longer show (final flatten cannot
            # happen mid-run; treat any mismatch as flat and reset).
            self.kind = None
            self.entry_price = 0
        if seq < self.warmup or self.hard_stopped:
            return []
        if seq < self.cooldown_until or seq < self.no_entry_until:
            self.signal = None
            return []
        return self._flat_orders(close, seq, sigma, slip, cash)

    # -- while holding ---------------------------------------------------------
    def _holding_orders(self, position, close, seq, sigma, slip):
        if self.kind is None:
            # A position with no recorded entry: flatten it, do not guess.
            return [self._send("sell", "exit", "qty", int(position["qty"]), slip)]
        held = seq - self.held_since
        qty = int(position["qty"])
        if self.kind == "core":
            if ret_bps(close, self.entry_price) <= -50:
                return [self._send("sell", "exit", "qty", qty, slip)]
            stop = clamp(100 + 3 * sigma, 130, 260)
            if close * BPS <= self.peak_close * (BPS - stop):
                return [self._send("sell", "exit", "qty", qty, slip)]
            if held >= CORE_MAX_BARS and ret_bps(close, self.entry_price) < CORE_TIME_MIN_BPS:
                return [self._send("sell", "exit", "qty", qty, slip)]
        else:  # scalp
            tp = 30 + 4 * sigma
            if close * BPS >= self.entry_price * (BPS + tp):
                return [self._send("sell", "exit", "qty", qty, slip)]
            trail = 26 + 2 * sigma
            if held >= 3 and close * BPS <= self.peak_close * (BPS - trail):
                return [self._send("sell", "exit", "qty", qty, slip)]
            if held >= SCALP_MAX_BARS:
                return [self._send("sell", "exit", "qty", qty, slip)]
        return []

    # -- while flat --------------------------------------------------------------
    def _flat_orders(self, close, seq, sigma, slip, cash):
        # An armed signal gets its confirmation window first.
        if self.signal is not None:
            sig = self.signal
            sig["age"] += 1
            tol = max(12, sigma // 2)
            if close * BPS < sig["trig_close"] * (BPS - tol):
                self.signal = None  # the knife is still falling
            elif close >= sig["trig_close"] and int(self.lows[-1]) * BPS >= sig["trig_low"] * (BPS - max(10, sigma)):
                role = sig["role"]
                self.signal = None
                if role == "core":
                    quote = self.sized_notional(CORE_BASE_USD, CORE_MIN_USD, sigma, IMPACT_CAP_CORE_BPS, cash)
                else:
                    quote = self.sized_notional(SCALP_BASE_USD, SCALP_MIN_USD, sigma, IMPACT_CAP_SCALP_BPS, cash)
                if quote > 0:
                    return [self._send("buy", role, "notional_quote_units", quote, slip)]
                return []
            elif sig["age"] > CONFIRM_MAX_BARS:
                self.signal = None
            else:
                return []  # still inside the confirmation window
            # Signal cancelled on this bar: fall through and re-scan.

        closes = self.closes
        n = len(closes)
        if n <= CORE_LOOKBACK or n < VOL_MIN_BARS:
            return []
        trig_low = min(self.lows[-3:]) if n >= 3 else int(self.lows[-1])

        # Core trigger: a real dip over the last 150 bars, sigma-scaled.
        core_threshold = clamp((5 * sigma) // 2, 120, 300)
        if ret_bps(close, closes[-1 - CORE_LOOKBACK]) <= -core_threshold:
            self.signal = {"role": "core", "trig_close": close, "trig_low": trig_low, "age": 0}
            return []

        # Scalp trigger: a sharp 3-bar drop while the tape is not crashing.
        look = min(n - 1, TREND_LOOKBACK)
        trend = ret_bps(close, closes[-1 - look]) if look >= 30 else 0
        scalp_threshold = max(30, 2 * sigma)
        if trend > -(35 + sigma) and ret_bps(close, closes[-1 - SCALP_LOOKBACK]) <= -scalp_threshold:
            self.signal = {"role": "scalp", "trig_close": close, "trig_low": trig_low, "age": 0}
            return []
        return []


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":"), ensure_ascii=False) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
