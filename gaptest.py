"""Gap paper test, run by fetch.py on every fresh hourly book (no game client needed).

Each hour: the same gap rules as FlipBoard's Gaps tab (Gap.Judge) are run on the full book, for each Style, with a
fixed budget. Every gap called is followed through the next hours: units real buyers bought at or above our relist
price (from the hourly diff) are units that would have bought ours (ours would be the cheapest at that price). When
the Style's time limit is up the call is closed: unsold units are marked at the market's lowest price then (what a
dump would fetch). Results go into FlipBoardData.gapTest so the addon can show them.

Conservative where unsure: only sales at >= our price count, undercutters' sales do not; deposits are not charged
(the cloud does not know vendor prices) but the 5% AH cut is.
"""
import math

CUT = 0.05
STEP_CAP = 1.25      # never plan above this x the median sale price (Gap.STEP_CAP)
MIN_PROOF = 3        # recent buyers who paid >= the relist price (Gap.MIN_PROOF)
STYLES = {           # Gap.STYLES
	"careful": {"roi": 0.30, "hours": 6, "chance": 40, "profitMul": 1.0, "minRate": 6},
	"normal": {"roi": 0.20, "hours": 12, "chance": 25, "profitMul": 0.6, "minRate": 3},
	"bold": {"roi": 0.12, "hours": 24, "chance": 10, "profitMul": 0.3, "minRate": 1},
}
KEEP_DAYS = 7
MIN_PROFIT = 1000    # 10s: FlipBoard's automatic minimum for small budgets, x the Style's share below
# Results are split by what the gap costs to buy, so it shows which sizes pay (no budget limit in the test).
BRACKETS = [("small", 5 * 10000), ("mid", 50 * 10000), ("big", None)]  # up to 5g, 5-50g, over 50g


def min_profit(style):
	# FlipBoard's minimum profit for a small budget (10s) x the Style's share, at least 3s.
	return max(300, int(MIN_PROFIT * STYLES[style]["profitMul"]))


def bracket(cost):
	for name, top in BRACKETS:
		if top is None or cost <= top:
			return name


def judge(levels, m, style, budget=None):
	"""levels: [(price, units)] cheapest first. m: the item's feed numbers. -> call dict or None."""
	st = STYLES[style]
	rate, sp = m["per_day"], m["sp"]
	if rate is None or rate < st["minRate"] or not sp or m["med"] is None or m["med"] <= 0:
		return None
	if m["sale_hours"] < 3 and m["sales7"] < 20:
		return None  # one burst of buyers
	if m["chance"] is not None and m["chance"] < st["chance"]:
		return None
	inflow = m["new_day"] or 0
	eff = max(rate * 0.1, rate - max(0, inflow - rate) * 0.5)
	hrs = min(st["hours"], 24)
	max_q = max(1, math.floor(eff * hrs / 24))
	fair_cap = round(m["med"] * STEP_CAP)
	best = None
	cum_q = cum_c = 0
	for i, (p, q) in enumerate(levels):
		cum_q += q
		cum_c += p * q
		if cum_q > max_q or (budget and cum_c > budget):
			break
		wall = levels[i + 1][0] if i + 1 < len(levels) else None
		sell = min(wall - 1, fair_cap) if wall else fair_cap
		net = sell * (1 - CUT)
		if net < p * (1 + st["roi"]):
			break
		paid = sum(1 for v in sp if v >= sell)
		eff_here = eff * paid / len(sp)
		block_h = cum_q / eff_here * 24 if eff_here > 0 else math.inf
		if paid < MIN_PROOF or block_h > hrs:
			break
		profit = cum_q * net - cum_c
		if not best or profit > best["profit"]:
			best = {"q": cum_q, "cost": cum_c, "top": p, "sell": sell, "profit": profit, "hrs": hrs}
	if best and best["profit"] >= min_profit(style):
		return best
	return None


def step(state, cur, snap, moves, metrics, budget):
	"""cur: this hour's book. moves: diff() of last hour -> this hour (may be empty). metrics: {item: {...}}."""
	state.setdefault("open", [])
	state.setdefault("done", [])
	# 1. Follow open calls: units bought at >= our price this hour would have been ours.
	if moves:
		for c in state["open"]:
			mv = moves.get(c["i"])
			if mv and len(mv) > 7:
				c["sold"] = min(c["q"], c["sold"] + sum(u for p, u in mv[7] if p >= c["sell"]))
	# 2. Close calls whose time is up (or that sold out).
	book_min = {}
	for _, item, var, q, price, _ in cur:
		if price < book_min.get(item, math.inf):
			book_min[item] = price
	still = []
	for c in state["open"]:
		if c["sold"] >= c["q"] or snap >= c["t"] + c["hrs"] * 3600:
			unsold = c["q"] - c["sold"]
			dump = min(c["sell"], book_min.get(c["i"], c["top"]))  # what the rest fetches now, at most our price
			c["pp"] = round(c["sold"] * c["sell"] * (1 - CUT) + unsold * dump * (1 - CUT) - c["cost"])
			c["closed"] = snap
			state["done"].append(c)
		else:
			still.append(c)
	state["open"] = still
	state["done"] = [c for c in state["done"] if c["closed"] > snap - KEEP_DAYS * 86400]
	# 3. New calls on this book (stackables only: gear variants make fake gaps). One open call per item and Style.
	by_item, variants = {}, set()
	for _, item, var, q, price, _ in cur:
		if var:
			variants.add(item)
		by_item.setdefault(item, {})
		by_item[item][price] = by_item[item].get(price, 0) + q
	busy = {(c["i"], c["s"]) for c in state["open"]}
	for item, lv in by_item.items():
		m = metrics.get(item)
		if not m or item in variants:
			continue
		levels = sorted(lv.items())
		for style in STYLES:
			if (item, style) in busy:
				continue
			call = judge(levels, m, style, budget)
			if call:
				call.update({"i": item, "s": style, "t": snap, "sold": 0})
				state["open"].append(call)
	return state


def summary(state):
	"""-> {style: "...", style_small: "...", style_mid: ..., style_big: ...}, each
	"closed:soldOut:unitsSold:units:paperProfit:cost:open" over the last KEEP_DAYS days."""
	out = {}
	for style in STYLES:
		for br in [None] + [b for b, _ in BRACKETS]:
			def keep(c):
				return c["s"] == style and (br is None or bracket(c["cost"]) == br)
			done = [c for c in state.get("done", []) if keep(c)]
			open_n = sum(1 for c in state.get("open", []) if keep(c))
			out[style if br is None else f"{style}_{br}"] = ":".join(str(v) for v in (
				len(done), sum(1 for c in done if c["sold"] >= c["q"]), sum(c["sold"] for c in done),
				sum(c["q"] for c in done), sum(c["pp"] for c in done), sum(c["cost"] for c in done), open_n))
	return out


def open_now(state, max_age=7200):
	"""Open calls made in the last max_age seconds of the newest call, not sold out yet: the gaps most likely still
	on the auction house. The addon checks these first. "item:style:top:sellAt:calledAt"."""
	opened = state.get("open", [])
	if not opened:
		return []
	newest = max(c["t"] for c in opened)
	keep = [c for c in opened if c["t"] >= newest - max_age and c["sold"] < c["q"]]
	keep.sort(key=lambda c: c["profit"], reverse=True)
	return [f'{c["i"]}:{c["s"]}:{c["top"]}:{c["sell"]}:{c["t"]}' for c in keep]


def recent(state, n=30):
	"""Newest closed calls: "item:style:qty:top:sellAt:sold:paperProfit:calledAt"."""
	done = sorted(state.get("done", []), key=lambda c: c["closed"], reverse=True)[:n]
	return [f'{c["i"]}:{c["s"]}:{c["q"]}:{c["top"]}:{c["sell"]}:{c["sold"]}:{c["pp"]}:{c["t"]}' for c in done]
