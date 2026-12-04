# FlipBoardFeed

Pulls Blizzard's hourly WoW Forever auction snapshot (EU API) and writes a `FlipBoardData` addon that
FlipBoard reads at `/reload`. Python 3, standard library only.

- `config.json`: client ID/secret (never share). Optional settings are listed at the top of `fetch.py`.
- `python fetch.py`: one run (~50 s: your house plus 11 others for region prices). Skips if Blizzard's snapshot
  hasn't changed. `--force` rewrites the addon.
- v2 (3 Dec 2026): sales estimated from hourly diffs (method at the top of `fetch.py`), sell chance, new listings
  per day, region price, neutral AH price. `archive/113/` keeps every hourly book for 14 days (~1.8 MB each,
  ~600 MB total) for backtests. `state/`: daily history + rolling 24 h of sales. Delete both to start over.
- `probe.py`, `explore.py`, `scan_ids.py`, `probe_out/`: the discovery scripts (not needed to run).

## WoW Forever API facts (found Dec 2026, undocumented by Blizzard)

- Namespace `dynamic-forever-eu`, host `eu.api.blizzard.com`. No realms or connected realms: rulesets.
- `/data/wow/ruleset/index`: 1 PvP, 2 Normal, 3 Roleplay, 15 Roleplay PvP.
- `/data/wow/ruleset/{r}/auctions/` (trailing slash, or `/auctions/index`) lists 15 houses. Same list for every ruleset.
- Houses: Alliance 110 PvP, 111 Normal, 112 Hardcore (empty), 119 RP, 123 RP-PvP. Horde 113, 114, 115, 120, 124 in
  the same order. Blackwater (neutral) 116, 117, 118, 121, 125.
  113 = Horde PvP confirmed by matching our own listings.
- `/data/wow/ruleset/{r}/auctions/{house}`: item auctions, `buyout` is per item, every listing quantity 1.
- `/data/wow/ruleset/{r}/auctions/{house}/commodities`: stackables, `unit_price` and `quantity`.
- New snapshot each hour at about :17. `Last-Modified` header is the snapshot time.

## Run it every hour

Set up 3 Dec 2026: config `output_dir` points at the game's AddOns folder, and the Windows scheduled task
"FlipBoardFeed" runs `pythonw fetch.py` hourly at :25 (no window). It logs to `feed.log`. Remove it with
`Unregister-ScheduledTask FlipBoardFeed`.

Original manual instructions:

The fetch writes to `out\FlipBoardData` by default. For the game to see it without copying, set
`"output_dir"` in config.json to `C:\\Program Files (x86)\\World of Warcraft\\_forever_\\Interface\\AddOns`
(Program Files may need write permission for your user). Then schedule it:

```powershell
schtasks /Create /TN "FlipBoardFeed" /SC HOURLY /ST 00:25 /TR "python \"D:\AI Games\Wow\FlipBoardFeed\fetch.py\""
```

## Running in the cloud

This repository runs `fetch.py` on GitHub Actions (`.github/workflows/feed.yml`) every 15 minutes, so no hourly
snapshot is missed while the PC sleeps. The Battle.net client ID and secret are repository secrets
(`BNET_CLIENT_ID`, `BNET_CLIENT_SECRET`). History, the last book and the finished `FlipBoardData` addon live in the
`data` branch, replaced by a single commit each run. On the PC, the scheduled task runs `pull.py`, which fetches that
branch and copies `out/FlipBoardData` into the game's AddOns folder when the snapshot is newer.
