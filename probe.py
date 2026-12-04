"""FlipBoardFeed probe: finds out whether Blizzard's web API serves WoW Forever auctions, and where.

Run:  python probe.py
Needs config.json next to this file (copy config.example.json and fill in your client ID and secret).
Only uses Python's standard library. The secret is never printed.

What it does, in order:
  1. Gets an access token from Battle.net (client credentials, EU).
  2. Tries a list of possible namespaces for WoW Forever and reports which ones answer.
  3. Lists the realms in each namespace that answers, so you can spot your Forever realm.
  4. For the first connected realm found (or the one you pass: python probe.py <namespace> <connectedRealmId>),
     tries the auction endpoints and reports how many listings came back and how old the snapshot is.
Raw answers are saved in probe_out/ so they can be read afterwards.
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "probe_out")

# Every name WoW Forever might go by in the API. Blizzard's namespaces are "dynamic-<flavor>-<region>";
# Forever's internal game type is "camelot" and its product code is "wowf", so those are tried first.
CANDIDATE_FLAVORS = [
	"forever", "camelot", "wowf", "wowforever", "classicforever",
	"classic1x", "classicann", "classic",  # the Classic lineage, for comparison
	None,  # plain retail "dynamic-eu", to prove the credentials work at all
]


def load_config():
	path = os.path.join(HERE, "config.json")
	cfg = {}
	if os.path.exists(path):
		with open(path, encoding="utf-8") as f:
			cfg = json.load(f)
	# In the cloud (GitHub Actions) the credentials come from repository secrets, never from a file.
	if os.environ.get("BNET_CLIENT_ID") and os.environ.get("BNET_CLIENT_SECRET"):
		cfg["client_id"] = os.environ["BNET_CLIENT_ID"]
		cfg["client_secret"] = os.environ["BNET_CLIENT_SECRET"]
	if not cfg.get("client_id"):
		sys.exit("config.json is missing. Copy config.example.json to config.json and fill in your client ID and secret.")
	if "paste" in cfg.get("client_id", "") or "paste" in cfg.get("client_secret", ""):
		sys.exit("config.json still has the placeholder text. Put your real client ID and secret in it.")
	cfg.setdefault("region", "eu")
	cfg.setdefault("locale", "en_GB")
	if cfg["region"] != "eu":
		print(f"Note: region in config.json is '{cfg['region']}', not 'eu'.")
	return cfg


def get_token(cfg):
	basic = base64.b64encode(f"{cfg['client_id']}:{cfg['client_secret']}".encode()).decode()
	req = urllib.request.Request(
		"https://oauth.battle.net/token",
		data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
		headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
	)
	try:
		with urllib.request.urlopen(req, timeout=20) as r:
			return json.load(r)["access_token"]
	except urllib.error.HTTPError as e:
		sys.exit(f"Battle.net refused the client ID/secret (HTTP {e.code}). Check config.json.")


def api_get(cfg, token, path, namespace, save_as=None):
	"""GET one API path. Returns (status, json-or-None, last_modified)."""
	q = {"namespace": namespace, "locale": cfg["locale"]}
	url = f"https://{cfg['region']}.api.blizzard.com{path}?{urllib.parse.urlencode(q)}"
	req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": "FlipBoardFeed/0.1"})
	try:
		with urllib.request.urlopen(req, timeout=120) as r:
			body = r.read()
			if save_as:
				os.makedirs(OUT, exist_ok=True)
				with open(os.path.join(OUT, save_as), "wb") as f:
					f.write(body)
			return r.status, json.loads(body), r.headers.get("Last-Modified")
	except urllib.error.HTTPError as e:
		return e.code, None, None
	except (urllib.error.URLError, TimeoutError) as e:
		return 0, str(e), None


def namespace_for(flavor, region):
	return f"dynamic-{flavor}-{region}" if flavor else f"dynamic-{region}"


def probe_auctions(cfg, token, ns, crid):
	print(f"\n== Auctions for connected realm {crid} in {ns}")
	# Classic-style servers have one house per faction, listed at auctions/index; retail has one at auctions.
	status, data, _ = api_get(cfg, token, f"/data/wow/connected-realm/{crid}/auctions/index", ns, f"{ns}_{crid}_auction_index.json")
	houses = []
	if status == 200 and isinstance(data, dict):
		for h in data.get("auctions", []):
			houses.append((h.get("id"), h.get("name")))
		print(f"  auctions/index: {len(houses)} house(s): {houses}")
	else:
		print(f"  auctions/index: HTTP {status}")
	paths = [(f"/data/wow/connected-realm/{crid}/auctions/{hid}", f"house {hid} ({name})") for hid, name in houses]
	paths.append((f"/data/wow/connected-realm/{crid}/auctions", "single house"))
	for path, label in paths:
		safe = label.split(" ")[1] if label.startswith("house") else "all"
		status, data, modified = api_get(cfg, token, path, ns, f"{ns}_{crid}_auctions_{safe}.json")
		if status == 200 and isinstance(data, dict):
			auctions = data.get("auctions", [])
			print(f"  {label}: {len(auctions)} listings, snapshot Last-Modified: {modified}")
			if auctions:
				print(f"    first listing: {json.dumps(auctions[0])[:300]}")
		else:
			print(f"  {label}: HTTP {status}")


def main():
	cfg = load_config()
	region = cfg["region"]
	token = get_token(cfg)
	print(f"Got a token for region {region.upper()}.")

	if len(sys.argv) >= 3:
		probe_auctions(cfg, token, sys.argv[1], sys.argv[2])
		return

	found = []
	for flavor in CANDIDATE_FLAVORS:
		ns = namespace_for(flavor, region)
		status, data, _ = api_get(cfg, token, "/data/wow/connected-realm/index", ns)
		count = len(data.get("connected_realms", [])) if status == 200 and isinstance(data, dict) else 0
		print(f"{ns:32s} HTTP {status}  connected realms: {count}")
		if status == 200 and count and flavor:
			found.append((ns, data))

	if not found:
		print("\nNo Forever-looking namespace answered. Send me this output and I'll try other names.")
		return

	for ns, data in found:
		status, realms, _ = api_get(cfg, token, "/data/wow/realm/index", ns, f"{ns}_realms.json")
		names = [r.get("name") for r in (realms or {}).get("realms", [])] if status == 200 else []
		print(f"\n== {ns}: {len(names)} realms")
		for n in sorted(str(x) for x in names):
			print("   ", n)

	# Try the auctions of the first connected realm in the first namespace that answered.
	ns, data = found[0]
	first = data["connected_realms"][0]["href"]
	crid = first.split("/connected-realm/")[1].split("?")[0]
	probe_auctions(cfg, token, ns, crid)
	print("\nTo test a different realm: python probe.py <namespace> <connectedRealmId>")


if __name__ == "__main__":
	main()
