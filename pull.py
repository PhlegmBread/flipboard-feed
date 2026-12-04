"""Download the cloud feed's newest FlipBoardData into the game's AddOns folder.

The hourly work runs on GitHub Actions (.github/workflows/feed.yml), so no snapshot is missed while this PC sleeps.
This script only copies the result: run it whenever (the scheduled task runs it hourly and at logon).

config.json keys used: "cloud_repo" (https URL of the private repo) and "output_dir" (the game's AddOns folder).
Git signs in through Git Credential Manager (a browser sign-in the first time, then remembered).
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CLONE = os.path.join(HERE, "cloud")
FILES = ["FlipBoardData.toc", "Data.lua"]


def log_setup():
	if sys.stdout is None:  # run through pythonw: no console
		f = open(os.path.join(HERE, "feed.log"), "a", encoding="utf-8")
		sys.stdout = sys.stderr = f
	print(time.strftime("%Y-%m-%d %H:%M:%S"), "pull:", end=" ")


def git(*args, binary=False):
	flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
	r = subprocess.run(["git", "-C", CLONE, *args], capture_output=True, creationflags=flags)
	if r.returncode != 0:
		raise RuntimeError(r.stderr.decode("utf-8", "replace").strip() or f"git {args[0]} failed")
	return r.stdout if binary else r.stdout.decode("utf-8", "replace")


def snapshot_of(text):
	m = re.search(r"snapshot = (\d+)", text)
	return int(m.group(1)) if m else 0


GH = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "GitHub CLI", "gh.exe")
STALE = 30 * 60  # GitHub's timer runs every 15 min when it works; a cloud commit older than this means it skipped


def kick_if_stale():
	"""GitHub's scheduled runs can lag or stop (new repos, busy times). While this PC is on, start a cloud run by hand
	when the newest cloud data is over 30 minutes old. The cloud still does the work; this only presses its button."""
	try:
		age = time.time() - int(git("log", "-1", "--format=%ct", "FETCH_HEAD").strip())
	except Exception:
		return
	if age < STALE or not os.path.exists(GH):
		return
	with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
		repo = json.load(f).get("cloud_repo", "")
	m = re.search(r"github\.com[/:]([^/]+/[^/.]+)", repo)
	if not m:
		return
	flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
	r = subprocess.run([GH, "workflow", "run", "feed.yml", "-R", m.group(1)], capture_output=True, creationflags=flags)
	print(f"cloud data {int(age // 60)} min old: started a cloud run{'' if r.returncode == 0 else ' (failed: ' + r.stderr.decode('utf-8', 'replace').strip() + ')'}.", end=" ")


def main():
	log_setup()
	with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
		cfg = json.load(f)
	repo, out_dir = cfg.get("cloud_repo"), cfg.get("output_dir")
	if not repo or not out_dir:
		print("config.json needs cloud_repo and output_dir.")
		return
	if not os.path.isdir(os.path.join(CLONE, ".git")):
		os.makedirs(CLONE, exist_ok=True)
		git("init", "--quiet")
		git("remote", "add", "origin", repo)
	git("fetch", "--quiet", "--depth", "1", "origin", "data")
	kick_if_stale()
	files = {name: git("show", f"FETCH_HEAD:out/FlipBoardData/{name}", binary=True) for name in FILES}
	new_snap = snapshot_of(files["Data.lua"].decode("utf-8", "replace"))
	addon = os.path.join(out_dir, "FlipBoardData")
	old_snap = 0
	try:
		with open(os.path.join(addon, "Data.lua"), encoding="utf-8") as f:
			old_snap = snapshot_of(f.read(4000))
	except OSError:
		pass
	if new_snap <= old_snap:
		print(f"already up to date (snapshot {time.strftime('%d %b %H:%M', time.gmtime(old_snap))} UTC).")
		return
	os.makedirs(addon, exist_ok=True)
	for name, data in files.items():
		tmp = os.path.join(addon, name + ".tmp")
		with open(tmp, "wb") as f:
			f.write(data)
		os.replace(tmp, os.path.join(addon, name))
	print(f"updated to snapshot {time.strftime('%d %b %H:%M', time.gmtime(new_snap))} UTC.")


if __name__ == "__main__":
	try:
		main()
	except Exception as e:  # keep the scheduled task quiet: the log says what went wrong
		print("failed:", e)
