#!/usr/bin/env python3
"""
shlii.io free-machine monitor.

Polls the public catalog (the same data the /market page renders), diffs it
against a local snapshot (shlii.json), and pushes a Telegram message whenever a
newly-available machine is priced at 0.

Design notes
------------
* A "machine" is a *plan* (規格) inside a *package* (節點). Free pricing lives at
  the plan level, so we track plans, keyed by "{package_id}:{plan_id}".
* The endpoint /api/packages/public returns the WHOLE catalog every time;
  filtering by region/search happens client-side in the SPA, so we just diff the
  full set. (?source=market would give market-only; we keep all so free
  *official* nodes are caught too.)
* Robustness first: a failed/garbled/Cloudflare-challenged fetch must NEVER be
  mistaken for "everything was removed". We require HTTP 200 + valid JSON with a
  non-trivial package list, else we abort WITHOUT touching the snapshot.
* Alert-before-persist: we only commit a free machine into the snapshot AFTER its
  Telegram push succeeds. A crash/Telegram outage therefore causes a re-alert
  next run (a harmless duplicate) rather than a silently missed free box.

Only the Python standard library is used, so CI needs no `pip install`.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

# --------------------------------------------------------------------------- #
# Config (all overridable via env)
# --------------------------------------------------------------------------- #
BASE = os.environ.get("SHLII_BASE", "https://shlii.io")
CATALOG_URL = f"{BASE}/api/packages/public"
REGIONS_URL = f"{BASE}/api/packages/public/regions"
CREATE_URL = f"{BASE}/instances/create"

STATE_FILE = os.environ.get("STATE_FILE", "shlii.json")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")

# If True, also alert when an *existing* machine's price drops to 0 (a paid node
# that adds/changes to a free plan). Set to "0" to match the strict "new + free"
# spec only.
ALERT_ON_BECOMES_FREE = os.environ.get("ALERT_ON_BECOMES_FREE", "1") != "0"

# Sanity guards against partial/blocked responses.
MIN_PACKAGES = int(os.environ.get("MIN_PACKAGES", "20"))   # abort if fewer
SHRINK_GUARD = float(os.environ.get("SHRINK_GUARD", "0.5"))  # abort if current < 50% of last

DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"  # print instead of sending TG

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def http_get_json(url: str, attempts: int = 3) -> dict:
    """GET JSON with retries. Raises on persistent failure / non-200 / bad body."""
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status}")
                raw = r.read().decode("utf-8", "replace")
            data = json.loads(raw)  # raises if Cloudflare returned HTML
            return data
        except Exception as e:  # noqa: BLE001 - we genuinely want to retry anything
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"GET {url} failed after {attempts} tries: {last}")


def tg_send(text: str) -> bool:
    """Send one Telegram message. Returns True on success."""
    if DRY_RUN:
        print("--- DRY_RUN message ---\n" + text + "\n-----------------------")
        return True
    if not TG_TOKEN or not TG_CHAT:
        print("WARN: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set; skipping send.")
        return False
    payload = json.dumps({
        "chat_id": TG_CHAT,
        "text": text,
        "disable_web_page_preview": True,
        # No parse_mode: node names may contain markdown/HTML-ish chars.
    }).encode()
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        req = urllib.request.Request(url, data=payload,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        print(f"Telegram HTTPError {e.code}: {e.read().decode('utf-8','replace')[:300]}")
    except Exception as e:  # noqa: BLE001
        print(f"Telegram send error: {e}")
    return False


# --------------------------------------------------------------------------- #
# Catalog parsing
# --------------------------------------------------------------------------- #
def build_region_map() -> dict[int, str]:
    """packageId -> region name. Best-effort; empty on any failure."""
    try:
        data = http_get_json(REGIONS_URL)
    except Exception as e:  # noqa: BLE001
        print(f"WARN: regions fetch failed ({e}); continuing without regions.")
        return {}
    out: dict[int, str] = {}
    for reg in data.get("regions", []):
        name = reg.get("code") or reg.get("name") or "?"
        for pid in reg.get("packageIds", []):
            out.setdefault(pid, name)  # first region wins
    return out


def parse_machines(catalog: dict) -> dict[str, dict]:
    """Flatten catalog -> {key: machine record}. Skips packages with no plans."""
    machines: dict[str, dict] = {}
    for pkg in catalog.get("packages", []):
        plans = pkg.get("plans") or []
        for pl in plans:
            key = f"{pkg['id']}:{pl['id']}"
            try:
                price = float(pl.get("price", "0"))
            except (TypeError, ValueError):
                price = float(pl.get("monthlyPrice", 0) or 0)
            machines[key] = {
                "pkg_id": pkg["id"],
                "plan_id": pl["id"],
                "source": pkg.get("sourceType", "market"),
                "pkg_name": (pkg.get("name") or "").strip(),
                "plan_name": (pl.get("name") or "").strip(),
                "pkg_desc": (pkg.get("description") or "").strip(),
                "cpu": pl.get("cpu"),
                "memory": pl.get("memory"),
                "disk": pl.get("disk"),
                "traffic": pl.get("trafficLimit"),  # bytes-as-string or None
                "net": pkg.get("network_mode", ""),
                "req": pkg.get("required_package_name"),
                "price": price,
            }
    return machines


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #
def human_mb(mb) -> str:
    if mb is None:
        return "?"
    try:
        mb = int(mb)
    except (TypeError, ValueError):
        return str(mb)
    if mb >= 1024:
        g = mb / 1024
        return f"{int(g)}GB" if g == int(g) else f"{g:.1f}GB"
    return f"{mb}MB"


def human_bytes(s) -> str:
    if not s:
        return "不限流量"
    try:
        n = int(s)
    except (TypeError, ValueError):
        return str(s)
    for unit, factor in (("TB", 1024**4), ("GB", 1024**3), ("MB", 1024**2)):
        if n >= factor:
            v = n / factor
            return f"{int(v)}{unit}" if v == int(v) else f"{v:.1f}{unit}"
    return f"{n}B"


def create_link(m: dict) -> str:
    return f"{CREATE_URL}?source={m['source']}&package={m['pkg_id']}"


def compose(m: dict, region_map: dict[int, str]) -> str:
    """The requested push format. Detail kept to <=2 lines."""
    region = region_map.get(m["pkg_id"])
    prefix = f"[{region}] " if region else ""

    name = m["pkg_name"] or "(未命名)"
    plan = m["plan_name"]
    line1 = f"{prefix}{name}" + (f" — {plan}" if plan and plan != name else "")

    specs = " · ".join([
        f"{m['cpu']}% CPU",
        human_mb(m["memory"]),
        human_mb(m["disk"]) + " 碟",
        human_bytes(m["traffic"]) + "/月",
        (m["net"] or "nat"),
    ])
    # If the node requires holding a paid instance, surface it (still 2 lines).
    if m.get("req"):
        specs += f" · 需先持有：{m['req']}"
    line2 = specs

    return (
        "✨ Shlii 免費主機 ✨\n"
        f"{line1}\n"
        f"{line2}\n"
        f"直達連結: {create_link(m)}"
    )


# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #
def load_state() -> dict | None:
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        print(f"WARN: could not read {STATE_FILE} ({e}); treating as first run.")
        return None


def save_state(machines: dict[str, dict]) -> None:
    state = {
        "version": 1,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "count": len(machines),
        "machines": machines,
    }
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, STATE_FILE)
    print(f"Wrote {STATE_FILE} ({len(machines)} machines).")


def is_free(m: dict) -> bool:
    return m.get("price", 1) <= 0


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    # 1) Fetch + sanity-check the catalog.
    try:
        catalog = http_get_json(CATALOG_URL)
    except Exception as e:  # noqa: BLE001
        print(f"ABORT: catalog fetch failed: {e}")
        return 1  # leave snapshot untouched

    current = parse_machines(catalog)
    if len(current) < MIN_PACKAGES:
        print(f"ABORT: only {len(current)} machines parsed (< {MIN_PACKAGES}); "
              "treating as a bad/blocked response.")
        return 1

    prev_state = load_state()

    # 2) First run: record baseline, do NOT alert.
    if not prev_state or "machines" not in prev_state:
        save_state(current)
        print(f"First run baseline recorded: {len(current)} machines "
              f"({sum(1 for m in current.values() if is_free(m))} free, not alerted).")
        return 0

    previous = prev_state["machines"]

    # Guard against a degraded response that lost most of the catalog.
    if len(current) < len(previous) * SHRINK_GUARD:
        print(f"ABORT: catalog shrank from {len(previous)} to {len(current)} "
              f"(< {SHRINK_GUARD:.0%}); likely a partial response. Snapshot kept.")
        return 1

    cur_keys, prev_keys = set(current), set(previous)
    added = cur_keys - prev_keys
    removed = prev_keys - cur_keys

    # 3) Decide which machines deserve a push.
    to_alert: list[str] = []
    for k in added:
        if is_free(current[k]):
            to_alert.append(k)
    if ALERT_ON_BECOMES_FREE:
        for k in cur_keys & prev_keys:
            if is_free(current[k]) and not is_free(previous.get(k, {})):
                to_alert.append(k)

    print(f"diff: +{len(added)} / -{len(removed)} ; free alerts queued: {len(to_alert)}")

    # 4) Build the next snapshot, but withhold any free machine whose push FAILS
    #    so it re-fires next run instead of being silently swallowed.
    next_state = dict(current)
    region_map = build_region_map() if to_alert else {}
    sent = 0
    for k in to_alert:
        if tg_send(compose(current[k], region_map)):
            sent += 1
        else:
            # Re-arm the alert: keep the OLD record (or drop the key) so the
            # transition is detected again on the next run.
            if k in previous:
                next_state[k] = previous[k]
            else:
                next_state.pop(k, None)
    print(f"Telegram sent: {sent}/{len(to_alert)}")

    # 5) Persist only if something actually changed (per spec: add/remove, and we
    #    also persist price changes so 'becomes free' can't loop forever).
    changed = bool(added or removed)
    if not changed:
        # detect any field change (e.g. price) to keep state honest
        changed = any(current[k] != previous.get(k) for k in cur_keys & prev_keys)
    if changed:
        save_state(next_state)
    else:
        print("No changes; snapshot left as-is.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
