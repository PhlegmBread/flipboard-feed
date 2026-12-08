"""FlipBoardFeed v2: pulls the hourly WoW Forever auction snapshots from Blizzard's API (EU) and writes a
FlipBoardData addon that FlipBoard reads after /reload.

Run:  python fetch.py            (once; the scheduled task runs it hourly at :25)
      python fetch.py --force    (rewrite the addon even if Blizzard's snapshot hasn't changed)

Settings in config.json (all optional except the client ID/secret):
  "ruleset": 1             1 PvP, 2 Normal, 3 Roleplay, 15 Roleplay PvP (all list the same houses)
  "house": 113             your house. Alliance 110/111/119/123, Horde 113/114/120/124 (PvP/Normal/RP/RP-PvP)
  "neutral_house": 116     Blackwater on your ruleset (116 PvP, 117 Normal, 121 RP, 125 RP-PvP; order inferred)
  "reference_houses": [...] other houses read for a "region" price (default: every house with listings)
  "output_dir": "out"      where the FlipBoardData folder is written (now: the game's AddOns folder)
  "history_days": 14       daily history kept per item
  "archive_days": 14       full hourly books of your house kept in archive/ (for backtests later; ~2 MB each)

How sales are estimated (Blizzard gives no sales, only the listings each hour):
  Between two snapshots, a listing that is gone and had 2+ hours left (LONG/VERY_LONG) did not expire: it sold or was
  cancelled. Buyers take the cheapest first, so it counts as SOLD only if nothing cheaper of the same item (same suffix)
  survived. If cheaper ones survived, a buyer skipped them: that was a CANCEL. A seller who cancels the cheapest and
  reposts lower looks like a sale, so new listings posted in the hour just under it cancel that sale out. A commodity
  listing whose quantity dropped while it stayed up was bought from: always a sale. Listings that vanish from the
  SHORT/MEDIUM buckets without being cheapest count as EXPIRED. Sell chance = sold / (sold + expired).
  Auction ids are handed out in order, so ids above last hour's highest id are new listings (inflow).

Per item in Data.lua ("a:b:c:..." in this order; prices are copper per unit, -1 = unknown):
  1 min now   2 market now (avg of cheapest 15% of units)   3 units listed   4 listings
  5 units sold in last 24h   6 7-day avg market   7 units sold per day (7d)   8 days of history
  9 average price paid (7d sales)   10 sell chance % (7d)   11 new units listed per day (7d)
  12 region price (median market over all houses)   13 neutral AH min   14 neutral AH units   15 avg units listed (7d)
"""
import gzip
import json
import os
import sys
import time
from email.utils import parsedate_to_datetime

import gaptest
import probe

HERE = os.path.dirname(os.path.abspath(__file__))
# FEED_DATA_DIR moves state/ and archive/ (the cloud run keeps them in a git branch); FEED_OUTPUT_DIR and
# FEED_ARCHIVE_DAYS override config.json there.
DATA = os.environ.get("FEED_DATA_DIR") or HERE
STATE = os.path.join(DATA, "state")
ARCHIVE = os.path.join(DATA, "archive")
NS = "dynamic-forever-eu"
VERSION = 2
TL = {"SHORT": 0, "MEDIUM": 1, "LONG": 2, "VERY_LONG": 3}
CANT_EXPIRE = 2          # time_left code LONG or longer: can't expire within the hour
MAX_GAP = 90 * 60        # only diff snapshots this close together
SAME_PRICE = 0.98        # a survivor must be 2% cheaper to count as "cheaper"
RELIST_BAND = 0.85       # a new listing 0-15% under a vanished one may be its seller reposting
ALL_HOUSES = [110, 111, 113, 114, 116, 117, 119, 120, 121, 123, 124, 125]


# ---------------------------------------------------------------- small helpers
def log_setup():
	# Run by the scheduler through pythonw (no window): there is no console, so keep a log instead.
	if sys.stdout is None:
		f = open(os.path.join(HERE, "feed.log"), "a", encoding="utf-8")
		sys.stdout = sys.stderr = f
	print(time.strftime("%Y-%m-%d %H:%M:%S"), end=" ")


def load_json(path, default):
	if not os.path.exists(path):
		return default
	opener = gzip.open if path.endswith(".gz") else open
	try:
		with opener(path, "rt", encoding="utf-8") as f:
			return json.load(f)
	except (OSError, ValueError):
		return default


def save_json(path, data):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	opener = gzip.open if path.endswith(".gz") else open
	with opener(path + ".tmp", "wt", encoding="utf-8") as f:
		json.dump(data, f, separators=(",", ":"))
	os.replace(path + ".tmp", path)


def fetch(cfg, token, path, required=True):
	for attempt in range(4):
		status, data, modified = probe.api_get(cfg, token, path, NS)
		if status == 200 and isinstance(data, dict):
			return data, modified
		if status in (429, 500, 502, 503, 504, 0):
			time.sleep(5 * (attempt + 1))
			continue
		break
	if required:
		sys.exit(f"{path}: HTTP {status}")
	return None, None


def fetch_house(cfg, token, ruleset, house, required=True):
	"""-> (listings, snapshot time, name). listings: [[id, item, variant, qty, unit price, time_left code], ...]"""
	base = f"/data/wow/ruleset/{ruleset}/auctions/{house}"
	data, modified = fetch(cfg, token, base, required)
	if data is None:
		return None, None, None
	comm, _ = fetch(cfg, token, base + "/commodities", required)
	out = []
	for a in data.get("auctions", []):
		price = a.get("buyout")
		if price:
			it = a["item"]
			var = ".".join(str(b) for b in it.get("bonus_lists", []))  # random suffix etc.
			q = a.get("quantity", 1)
			out.append([a["id"], it["id"], var, q, price // max(1, q), TL.get(a.get("time_left"), 1)])
	for a in (comm or {}).get("auctions", []):
		price = a.get("unit_price")
		if price:
			out.append([a["id"], a["item"]["id"], "", a.get("quantity", 1), price, TL.get(a.get("time_left"), 1)])
	snap = int(parsedate_to_datetime(modified).timestamp()) if modified else int(time.time())
	name = data.get("name")
	if isinstance(name, dict):
		name = name.get("en_GB") or next(iter(name.values()), "")
	return out, snap, name or ""


def item_stats(listings):
	"""-> {item: [min, market, qty, listings]}; market = average of the cheapest 15% of units."""
	by_item = {}
	for _, item, _, q, price, _ in listings:
		by_item.setdefault(item, []).append((price, q))
	stats = {}
	for item, rows in by_item.items():
		rows.sort()
		total = sum(q for _, q in rows)
		want = max(1, int(total * 0.15 + 0.999))
		got, spent = 0, 0
		for price, q in rows:
			take = min(q, want - got)
			got += take
			spent += take * price
			if got >= want:
				break
		stats[item] = [rows[0][0], spent // got, total, len(rows)]
	return stats


# ---------------------------------------------------------------- the hourly diff
PRIOR_WEIGHT = 8  # outcomes' worth of the house average mixed into each item's sell chance


def diff(prev, cur):
	"""Compare two books of the same house.
	-> {item: [sold units, sold copper, expired units, cancelled units, new units, sales]}
	"sales" counts separate purchases (one listing gone or bought from), not units: one buyer taking a stack of 20 is one."""
	prev_max = max((l[0] for l in prev), default=0)
	cur_by_id = {l[0]: l for l in cur}
	groups = {}
	for l in prev:
		groups.setdefault((l[1], l[2]), []).append(l)
	new_by_group = {}
	for l in cur:
		if l[0] > prev_max:
			new_by_group.setdefault((l[1], l[2]), []).append(l)
	out = {}
	reposts = {}  # (item, variant) -> new units taken as a seller reposting a vanished cheapest listing

	def row(item):
		r = out.get(item)
		if r is None:
			r = out[item] = [0, 0, 0, 0, 0, 0, [], []]  # [6]: price each of every separate sale, [7]: [price, units]
		return r

	for (item, var), ls in groups.items():
		survivors = sorted(l[4] for l in ls if l[0] in cur_by_id)
		cheapest_survivor = survivors[0] if survivors else None
		candidates = []  # (price, units) that look sold
		for l in ls:
			aid, _, _, q, price, tl = l
			now = cur_by_id.get(aid)
			if now is not None:
				if now[3] < q:  # bought from while it stayed up: a sure sale
					r = row(item)
					r[0] += q - now[3]
					r[1] += (q - now[3]) * price
					r[5] += 1
					r[6].append(price)
					r[7].append([price, q - now[3]])
				continue
			at_bottom = cheapest_survivor is None or cheapest_survivor >= price * SAME_PRICE
			if at_bottom and tl >= CANT_EXPIRE:
				candidates.append((price, q))
			elif at_bottom:
				pass  # cheapest but could have expired: unknowable, ignored
			elif tl >= CANT_EXPIRE:
				row(item)[3] += q
			else:
				row(item)[2] += q
		if candidates:
			# Reposts: new listings just under a vanished cheapest one are probably its seller undercutting himself.
			top = max(p for p, _ in candidates)
			low = min(p for p, _ in candidates)
			reposted = sum(n[3] for n in new_by_group.get((item, var), []) if low * RELIST_BAND <= n[4] < top)
			candidates.sort()
			r = row(item)
			left = sum(q for _, q in candidates) - reposted
			for price, q in candidates:  # the cheapest went first
				if left <= 0:
					break
				take = min(q, left)
				r[0] += take
				r[1] += take * price
				r[5] += 1
				r[6].append(price)
				r[7].append([price, take])
				left -= take
			if reposted:
				r[3] += min(reposted, sum(q for _, q in candidates))
				reposts[(item, var)] = reposted
	# Fresh cheap supply, the same measure as FlipBoard's live scans: new units priced near the bottom of the book
	# (up to 1.5x the lowest), not counting the reposts matched above. Every new listing at any price would make
	# a steady market look flooded (in a steady market new listings roughly equal sales).
	cur_min = {}
	for l in cur:
		k = (l[1], l[2])
		if k not in cur_min or l[4] < cur_min[k]:
			cur_min[k] = l[4]
	for key, ns in new_by_group.items():
		floor_p = cur_min[key]
		cut = max(floor_p * 1.5, floor_p + 5)
		cheap = sum(n[3] for n in ns if n[4] <= cut) - reposts.get(key, 0)
		if cheap > 0:
			row(key[0])[4] += cheap
	return out


# ---------------------------------------------------------------- main
def main():
	log_setup()
	force = "--force" in sys.argv
	cfg = probe.load_config()
	ruleset = int(cfg.get("ruleset", 1))
	house = int(cfg.get("house", 113))
	neutral = int(cfg.get("neutral_house", 116))
	refs = [int(h) for h in cfg.get("reference_houses", ALL_HOUSES)]
	days_kept = int(cfg.get("history_days", 14))
	archive_days = float(os.environ.get("FEED_ARCHIVE_DAYS") or cfg.get("archive_days", 14))
	out_dir = os.environ.get("FEED_OUTPUT_DIR") or cfg.get("output_dir", "out")
	if not os.path.isabs(out_dir):
		out_dir = os.path.join(HERE, out_dir)

	token = probe.get_token(cfg)
	cur, snap, name = fetch_house(cfg, token, ruleset, house)
	meta = load_json(os.path.join(STATE, "meta.json"), {})
	fresh = not (meta.get("v") == VERSION and meta.get("snap") == snap and meta.get("house") == house)
	if not fresh and not force:
		print(f"Snapshot unchanged ({time.strftime('%H:%M', time.gmtime(snap))} UTC); nothing to do.")
		return

	# Other houses: a region price for every item, and the neutral AH for cross-house trades.
	region = {}
	neutral_stats = {}
	for h in refs:
		if h == house:
			ls = cur
		else:
			ls, _, _ = fetch_house(cfg, token, ruleset, h, required=False)
			if not ls:
				continue
		st = item_stats(ls)
		for item, s in st.items():
			region.setdefault(item, []).append(s[1])
		if h == neutral:
			neutral_stats = st
	if neutral not in refs:
		ls, _, _ = fetch_house(cfg, token, ruleset, neutral, required=False)
		neutral_stats = item_stats(ls or [])
	stats = item_stats(cur)

	# Archive this book; the newest older one is "last hour".
	adir = os.path.join(ARCHIVE, str(house))
	os.makedirs(adir, exist_ok=True)
	older = sorted(int(f.split(".")[0]) for f in os.listdir(adir) if f.endswith(".json.gz") and int(f.split(".")[0]) < snap)
	prev_snap = older[-1] if older else None
	hist_path = os.path.join(STATE, "history.json.gz")
	hist = load_json(hist_path, {})
	if hist.get("v") != VERSION or hist.get("house") != house:
		hist = {"v": VERSION, "house": house, "items": {}, "hours": {}}
	recent_path = os.path.join(STATE, "recent.json.gz")
	recent = load_json(recent_path, {})
	if recent.get("v") != VERSION:
		recent = {"v": VERSION, "snaps": []}
	day = snap // 86400

	moves = {}
	if fresh:
		if prev_snap and snap - prev_snap <= MAX_GAP:
			prev = load_json(os.path.join(adir, f"{prev_snap}.json.gz"), {}).get("l")
			if prev:
				moves = diff(prev, cur)
				hist["hours"][str(day)] = hist["hours"].get(str(day), 0) + 1
		elif prev_snap:
			print(f"Last book is {(snap - prev_snap) // 60} min old: no sales counted this hour.", end=" ")
		save_json(os.path.join(adir, f"{snap}.json.gz"), {"snap": snap, "l": cur})
		for old in older:
			if old < snap - archive_days * 86400:
				os.remove(os.path.join(adir, f"{old}.json.gz"))

		# Daily rows: [day, market sum, samples, lowest min, sold, sold copper, expired, cancelled, new, qty sum,
		#              min sum, sales (separate purchases), sale hours (hourly snapshots with at least one sale)]
		def day_row(item):
			rows = hist["items"].setdefault(str(item), [])
			if not rows or rows[-1][0] != day:
				rows.append([day, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])
			r = rows[-1]
			if len(r) < 11:
				r.append(r[1])  # rows written before min sum was kept: the market sum stands in
			if len(r) < 12:
				r.append(r[4])  # before sales were counted apart from units: units stand in
			if len(r) < 13:
				r.append(1 if r[11] else 0)  # before sale hours were kept: assume one burst (the cautious guess)
			return r
		items = hist["items"]
		for item, (mn, mkt, q, n) in stats.items():
			r = day_row(item)
			r[1] += mkt
			r[2] += 1
			r[3] = mn if r[2] == 1 else min(r[3], mn)
			r[9] += q
			r[10] += mn
		for item, m in moves.items():
			r = day_row(item)
			for i in range(5):
				r[4 + i] += m[i]
			r[11] += m[5]
			if m[5]:
				r[12] += 1
				# What each separate buyer paid (last 7 days, newest 30): the price most buyers pay, and how many
				# would pay a given price, instead of one average a single big sale can drag.
				sp = hist.setdefault("sp", {}).setdefault(str(item), [])
				sp.extend([snap, p] for p in m[6])
				del sp[:-30]
		# The lowest price each hour for the last 6 hours: FlipBoard's "price is falling right now" check.
		recent["mins"] = [s for s in recent.get("mins", []) if snap - 6 * 3600 - 600 < s[0] < snap]
		recent["mins"].append([snap, {str(k): s[0] for k, s in stats.items()}])
		cutoff = day - days_kept
		for k in list(items):
			items[k] = [r for r in items[k] if r[0] > cutoff]
			if not items[k]:
				del items[k]
		hist["hours"] = {d: h for d, h in hist["hours"].items() if int(d) > cutoff}
		sp_all = hist.setdefault("sp", {})
		for k in list(sp_all):
			sp_all[k] = [e for e in sp_all[k] if e[0] > snap - 7 * 86400]
			if not sp_all[k]:
				del sp_all[k]
		recent["snaps"] = [s for s in recent["snaps"] if snap - 86400 < s[0] < snap]
		recent["snaps"].append([snap, {str(k): m[0] for k, m in moves.items() if m[0]}])
		save_json(hist_path, hist)
		save_json(recent_path, recent)
		save_json(os.path.join(STATE, "meta.json"), {"v": VERSION, "house": house, "snap": snap})

	sold24 = {}
	for _, s in recent["snaps"]:
		for k, v in s.items():
			sold24[k] = sold24.get(k, 0) + v

	# ------------------------------------------------------------ write the addon
	lines = []
	items = hist["items"]
	# The house-wide share of listings that sell before they run out: what an item with little data of its own is
	# assumed to do. Each item's own record pulls away from it as evidence comes in (PRIOR_WEIGHT outcomes' worth),
	# so one expired listing no longer reads as "never sells".
	all_s = all_e = 0
	for rs in items.values():
		for r in rs:
			if r[0] > day - 7:
				all_s += r[4]
				all_e += r[6]
	house_chance = all_s / (all_s + all_e) if all_s + all_e else 0.55
	metrics = {}  # per item, for the gap paper test (gaptest.py)
	for item in sorted(set(stats) | {int(k) for k in sold24}):
		mn, mkt, q, n = stats.get(item, [-1, -1, 0, 0])
		rows = [r for r in items.get(str(item), []) if r[0] > day - 7]
		mrows = [r for r in rows if r[2]]
		avg7 = int(sum(r[1] / r[2] for r in mrows) / len(mrows)) if mrows else mkt
		avgq = int(sum(r[9] / r[2] for r in mrows) / len(mrows)) if mrows else q
		hours7 = sum(hist["hours"].get(str(r[0]), 0) for r in rows) or 0
		sold7, val7, exp7, new7 = (sum(r[i] for r in rows) for i in (4, 5, 6, 8))
		# Rates a day never scale up a short watch: under 24 hours watched counts as 24 (5 sales seen in 4 hours is
		# "5 a day", not "30 a day"; one burst of buyers is not steady demand).
		span = max(hours7, 24)
		per_day = round(sold7 * 24 / span) if hours7 else -1
		new_day = round(new7 * 24 / span) if hours7 else -1
		paid = val7 // sold7 if sold7 else -1
		outcomes = sold7 + exp7
		chance = round(100 * (sold7 + PRIOR_WEIGHT * house_chance) / (outcomes + PRIOR_WEIGHT)) if hours7 else -1
		sales7 = sum((r[11] if len(r) > 11 else r[4]) for r in rows)
		sales_day = round(sales7 * 24 / span, 1) if hours7 else -1
		# Spread: in how many hourly snapshots, and on how many days, buyers were seen (one burst = 1 hour).
		def sales_of(r):
			return r[11] if len(r) > 11 else r[4]
		sale_hours = sum((r[12] if len(r) > 12 else (1 if sales_of(r) else 0)) for r in rows)
		sale_days = sum(1 for r in rows if sales_of(r))
		sp = sorted(e[1] for e in hist.get("sp", {}).get(str(item), []))
		med_sale = sp[len(sp) // 2] if sp else -1
		reg = sorted(region.get(item, []))
		reg_price = reg[len(reg) // 2] if reg else -1
		nm = neutral_stats.get(item)
		if hours7:
			metrics[item] = {"per_day": per_day, "new_day": new_day, "chance": chance, "sale_hours": sale_hours,
				"sales7": sales7, "sp": sp, "med": med_sale if med_sale > 0 else None}
		lines.append(f'[{item}]="{mn}:{mkt}:{q}:{n}:{sold24.get(str(item), 0)}:{avg7}:{per_day}:{len(mrows)}:'
			f'{paid}:{chance}:{new_day}:{reg_price}:{nm[0] if nm else -1}:{nm[2] if nm else 0}:{avgq}:'
			f'{outcomes}:{sales_day}:{hours7}:{sale_hours}:{sale_days}:{med_sale}",')
	hours_total = sum(hist["hours"].values())

	# Gap paper test (gaptest.py): call gaps on this book, follow earlier calls through this hour's sales.
	# Never lets the price feed itself fail: an error here is printed and the test skipped this hour.
	gt_sum, gt_recent, gt_open = {}, [], []
	try:
		gt_path = os.path.join(STATE, "gaptest.json.gz")
		gt = load_json(gt_path, {})
		if fresh:
			gt = gaptest.step(gt, cur, snap, moves, metrics, cfg.get("gap_budget"))  # None = no budget limit
			save_json(gt_path, gt)
		gt_sum, gt_recent, gt_open = gaptest.summary(gt), gaptest.recent(gt), gaptest.open_now(gt)
	except Exception as e:  # noqa: BLE001
		print(f"Gap test skipped: {e!r}", end=" ")

	addon = os.path.join(out_dir, "FlipBoardData")
	os.makedirs(addon, exist_ok=True)
	with open(os.path.join(addon, "FlipBoardData.toc"), "w", encoding="utf-8", newline="\n") as f:
		f.write("## Interface: 16001\n## Title: FlipBoard Data\n"
			"## Notes: Hourly auction prices from Blizzard's API, written by FlipBoardFeed. Read by FlipBoard.\n"
			"## Author: FlipBoardFeed\n## Version: 2\n\nData.lua\n")
	tmp = os.path.join(addon, "Data.lua.tmp")
	with open(tmp, "w", encoding="utf-8", newline="\n") as f:
		f.write("-- Written by FlipBoardFeed (fetch.py). Do not edit: it is replaced every hour.\n")
		f.write("-- Each item: min:market:qty:listings:sold24h:avg7:soldPerDay:days:paid7:sellChance:newPerDay:"
			"region:neutralMin:neutralQty:avgQty:outcomes:salesPerDay:hoursWatched:saleHours:saleDays:medianSale"
			" (copper per unit, -1 unknown)\n"
			"-- Rates a day use at least 24 hours watched. saleHours: hourly snapshots with a sale (7 days).\n"
			"-- medianSale: the middle price of separate sales (7 days). sales: those prices, oldest first.\n"
			"-- sellChance: share of units that sold before their auction ran out, pulled toward the house average\n"
			"-- while outcomes (units seen sold or expired) are few. salesPerDay counts separate purchases, not units.\n")
		f.write(f'FlipBoardData = {{ v = {VERSION}, ruleset = {ruleset}, house = {house}, neutral = {neutral}, '
			f'name = {json.dumps(name)},\nsnapshot = {snap}, written = {int(time.time())}, hours = {hours_total}, items = {{\n')
		f.write("\n".join(lines))
		f.write("\n},\n")
		# Daily history, the same shape FlipBoard keeps from its own scans, so it can save it beside them.
		# Per item: "day:lowest:avgLowest:avgQty:samples:sold:soldCopper:salesHours:newUnits|..." (UTC days).
		f.write("-- days: day:lowest:avgLowest:avgQty:samples:sold:soldCopper:salesHours:newUnits:sales, | between days\n")
		f.write("days = {\n")
		day_lines = []
		for k, rows in items.items():
			parts = []
			for r in rows:
				if not r[2] and not r[4]:
					continue
				n = r[2]
				avg_min = int((r[10] if len(r) > 10 else r[1]) / n) if n else 0
				sales = r[11] if len(r) > 11 else r[4]
				parts.append(f"{r[0]}:{r[3]}:{avg_min}:{int(r[9] / n) if n else 0}:{n}:{r[4]}:{r[5]}:"
					f"{hist['hours'].get(str(r[0]), 0)}:{r[8]}:{sales}:{r[12] if len(r) > 12 else (1 if sales else 0)}")
			if parts:
				day_lines.append(f'[{k}]="{"|".join(parts)}",')
		f.write("\n".join(day_lines))
		f.write("\n},\n")
		# The lowest price at each of the last hourly snapshots, oldest first (times in hourTimes).
		mins = recent.get("mins", [])
		f.write("hourTimes = {" + ",".join(str(s[0]) for s in mins) + "},\n")
		f.write("-- hourly: lowest price at each hourTimes snapshot, -1 = none listed\n")
		f.write("hourly = {\n")
		hour_lines = []
		for item in stats:
			vals = [str(s[1].get(str(item), -1)) for s in mins]
			if sum(1 for v in vals if v != "-1") >= 2:
				hour_lines.append(f'[{item}]="{":".join(vals)}",')
		f.write("\n".join(hour_lines))
		f.write("\n},\n")
		f.write("sales = {\n")
		f.write("\n".join(f'[{k}]="{":".join(str(e[1]) for e in v)}",' for k, v in hist.get("sp", {}).items() if v))
		f.write("\n},\n")
		# Gap paper test, run here every hour (gaptest.py). Per Style, last 7 days:
		# "closed:soldOut:unitsSold:units:paperProfit:cost:open"; gapCalls: newest closed calls
		# "item:style:qty:top:sellAt:sold:paperProfit:calledAt".
		f.write("gapTest = { budget = " + str(int(cfg.get("gap_budget") or 0)) + ", "
			+ ", ".join(f'{k} = "{v}"' for k, v in gt_sum.items()) + " },\n")
		f.write("gapCalls = {" + ",".join(f'"{c}"' for c in gt_recent) + "},\n")
		# gapOpen: gaps the test called in the last 2 h and not sold out, best first ("item:style:top:sellAt:calledAt").
		# The Gaps tab checks these live before anything else.
		f.write("gapOpen = {" + ",".join(f'"{c}"' for c in gt_open) + "},\n")
		f.write("}\n")
	os.replace(tmp, os.path.join(addon, "Data.lua"))

	tot = [sum(m[i] for m in moves.values()) for i in range(5)] if moves else [0] * 5
	print(f"{name} {house}: snapshot {time.strftime('%H:%M', time.gmtime(snap))} UTC, {len(cur)} listings, "
		f"{len(stats)} items; this hour {tot[0]} sold, {tot[2]} expired, {tot[3]} cancelled, {tot[4]} new; "
		f"{len(region)} items priced region-wide; {hours_total} hours of sales history.")


if __name__ == "__main__":
	main()
