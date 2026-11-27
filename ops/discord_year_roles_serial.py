#!/usr/bin/env python3
"""Serial Discord year-role assignment: 2022 (resume) -> 2021 -> 2023 -> 2024 -> 2025.
One worker only. Pace ~1 req/5s on the PUT member-role route (guild-shared bucket).
Idempotent, checkpointed, resumable. Read-only except authorized role create + assign.
No Discord messages are ever sent.
"""
import json, os, sys, time, urllib.request, urllib.error, urllib.parse

GUILD_ID = "895349295975370802"
API = "https://discord.com/api/v10"
BOTOPS = os.path.expanduser("~/workspace/bot-ops")
LOG_PATH = os.path.join(BOTOPS, "discord_year_roles_serial.log")
PACE = 5.2  # seconds between PUT attempts (bucket ~1/5s, stay conservative)

# execution order: 2022 first (resume from checkpoint), then the rest
YEARS = [
    (2022, 0x9B59B6),  # purple, already created
    (2021, 0x1ABC9C),  # cyan
    (2023, 0x2ECC71),  # green
    (2024, 0xE67E22),  # orange
    (2025, 0x3498DB),  # blue
]

LOGF = None  # stdout is redirected to the log file; do not double-write

def log(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)

class ApiError(Exception):
    def __init__(self, status, msg):
        self.status = status
        super().__init__(msg)

def load_token():
    with open(os.path.expanduser("~/workspace/user/files/env.txt")) as f:
        for line in f:
            if line.startswith("DISCORD_BOT_TOKEN="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("token not found")

TOKEN = load_token()

def req(method, path, body=None, params=None, max_retries=10):
    """Returns (status, data). Raises ApiError on unrecoverable HTTP errors."""
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    headers = {
        "Authorization": f"Bot {TOKEN}",
        "Content-Type": "application/json",
        "User-Agent": "BigTreeBot/1.0 (discord_admin_setup)",
        "Accept": "application/json",
    }
    for attempt in range(max_retries):
        r = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=30) as resp:
                raw = resp.read().decode() or "null"
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")[:600]
            if e.code == 429:
                try:
                    retry = float(json.loads(raw).get("retry_after", 5)) + 2.0
                except Exception:
                    retry = 7.0
                log(f"429 {method} {path} -> sleep {retry:.1f}s (attempt {attempt+1})")
                time.sleep(retry)
                continue
            # 403 covers Cloudflare 1010 transient blocks; 5xx are transient
            if e.code in (403, 500, 502, 503, 504) and attempt < max_retries - 1:
                wait = min(180, 10 * (attempt + 1))
                log(f"HTTP {e.code} transient {method} {path} ({raw[:90]!r}) -> sleep {wait}s")
                time.sleep(wait)
                continue
            if e.code == 404:
                return 404, None
            raise ApiError(e.code, f"HTTP {e.code} {method} {path}: {raw[:200]}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            wait = min(300, 15 * (attempt + 1))
            log(f"NETWORK {type(e).__name__} {method} {path}: {e} -> sleep {wait}s (attempt {attempt+1})")
            time.sleep(wait)
            continue
    raise ApiError(-1, f"FAILED after {max_retries} retries: {method} {path}")

def wait_for_guild(max_wait_s=6 * 3600):
    """Block until guild-scoped endpoints recover (handles 40333 'internal
    network error' storms). Returns True when healthy, False on timeout."""
    waited = 0
    step = 60
    while waited < max_wait_s:
        try:
            status, _ = req("GET", f"/guilds/{GUILD_ID}/roles", max_retries=2)
            if status == 200:
                log("guild endpoints healthy again")
                return True
        except ApiError as e:
            log(f"guild still unhealthy (HTTP {e.status}); waiting {step}s "
                f"(total waited {waited // 60}min)")
        time.sleep(step)
        waited += step
    log("guild did not recover within limit; aborting")
    return False

def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)

def fetch_all_members():
    members = []
    after = "0"
    while True:
        status, page = req("GET", f"/guilds/{GUILD_ID}/members",
                           params={"limit": 1000, "after": after})
        if not page:
            break
        members.extend(page)
        after = page[-1]["user"]["id"]
        log(f"members fetched so far: {len(members)}")
        if len(page) < 1000:
            break
    log(f"TOTAL members fetched: {len(members)}")
    return members

def ensure_role(name, color):
    status, roles = req("GET", f"/guilds/{GUILD_ID}/roles")
    role = next((r for r in roles if r["name"] == name), None)
    if role:
        log(f"Role '{name}' already exists id={role['id']}")
        return role["id"]
    status, role = req("POST", f"/guilds/{GUILD_ID}/roles",
                       body={"name": name, "color": color,
                             "mentionable": False, "hoist": False})
    log(f"Created role '{name}' id={role['id']}")
    return role["id"]

def assign_year(year, color, targets, carry_done):
    """targets: list of user_ids. carry_done: set of already-processed ids."""
    t0 = time.time()
    role_id = ensure_role(str(year), color)
    pf = os.path.join(BOTOPS, f"discord_role_{year}_progress.json")
    prog = json.load(open(pf)) if os.path.exists(pf) else {}
    done = set(prog.get("done", [])) | set(carry_done or [])
    failed = list(prog.get("failed", []))
    failed_ids = {f["user_id"] for f in failed}
    # allow retry of previously failed
    pending = [u for u in targets if u not in done or u in failed_ids]
    # drop stale failed entries for ids we will retry now
    failed = [f for f in failed if f["user_id"] not in set(pending)]
    failed_ids = {f["user_id"] for f in failed}
    done = {u for u in done if u not in set(pending)}

    log(f"[{year}] role_id={role_id} total_targets={len(targets)} "
        f"already_done={len(done)} pending={len(pending)}")
    added = 0
    skipped_prev = len(done)
    consec_fail = 0
    for i, uid in enumerate(pending):
        try:
            status, _ = req("PUT", f"/guilds/{GUILD_ID}/members/{uid}/roles/{role_id}")
            if status == 404:
                failed.append({"user_id": uid, "reason": "member left (404)"})
                consec_fail = 0
            else:
                added += 1
                consec_fail = 0
            done.add(uid)
        except ApiError as e:
            failed.append({"user_id": uid, "reason": f"HTTP {e.status}: {e}"})
            done.add(uid)  # do not hammer the same id forever; recorded for review
            consec_fail += 1
            if consec_fail >= 3:
                log(f"[{year}] {consec_fail} consecutive failures; "
                    f"entering guild cooldown probe")
                save_json(pf, {"role_id": role_id, "year": year, "total": len(targets),
                               "done": sorted(done), "failed": failed})
                if not wait_for_guild():
                    log(f"[{year}] guild never recovered; aborting year")
                    break
                consec_fail = 0
        if (i + 1) % 10 == 0 or (i + 1) == len(pending):
            save_json(pf, {"role_id": role_id, "year": year, "total": len(targets),
                           "done": sorted(done), "failed": failed})
            log(f"[{year}] progress {i+1}/{len(pending)} added_this_run={added} failed={len(failed)}")
        time.sleep(PACE)
    save_json(pf, {"role_id": role_id, "year": year, "total": len(targets),
                   "done": sorted(done), "failed": failed})
    elapsed = time.time() - t0
    # report
    rep = os.path.join(BOTOPS, f"discord_role_{year}_report.md")
    with open(rep, "w") as f:
        f.write(f"# Discord 身份组「{year}」执行报告（{time.strftime('%Y-%m-%d')}）\n\n")
        f.write(f"- 角色 ID: `{role_id}`\n")
        f.write(f"- 目标总数: {len(targets)}（{year} 年加入的人类成员，已排除机器人）\n")
        f.write(f"- 本次成功添加: {added}\n")
        f.write(f"- 跳过（此前已处理）: {skipped_prev}\n")
        f.write(f"- 失败: {len(failed)}\n")
        f.write(f"- 耗时: {elapsed/60:.1f} 分钟\n")
        if failed:
            f.write("\n## 失败名单\n")
            for x in failed:
                f.write(f"- {x['user_id']}: {x['reason']}\n")
    log(f"[{year}] DONE added={added} skipped_prev={skipped_prev} failed={len(failed)} "
        f"elapsed={elapsed/60:.1f}min")
    return {"year": year, "role_id": role_id, "total": len(targets),
            "added": added, "skipped_prev": skipped_prev,
            "failed": len(failed), "elapsed_min": round(elapsed/60, 1)}

def main():
    t_all = time.time()
    log("=== serial year-role assignment start ===")
    if not wait_for_guild():
        log("guild endpoints unavailable at start; aborting")
        print("FINAL_SUMMARY:" + json.dumps({"years": [], "total_hours": 0,
                                             "aborted": "guild_unhealthy_at_start"}))
        return
    members = fetch_all_members()
    buckets = {}
    for m in members:
        u = m.get("user", {})
        if u.get("bot"):
            continue
        ja = m.get("joined_at", "")
        if len(ja) >= 4 and ja[:4].isdigit():
            buckets.setdefault(int(ja[:4]), []).append(u["id"])
    for y in sorted(buckets):
        log(f"join-year {y}: {len(buckets[y])} humans")

    summary = []
    # 2022: resume from /tmp checkpoint (authoritative targets list)
    p2022 = "/tmp/assign_role_2022_progress.json"
    if os.path.exists(p2022):
        old = json.load(open(p2022))
        t22 = list(old.get("targets", []))
        d22 = set(old.get("done", []))
        log(f"2022 checkpoint loaded: targets={len(t22)} done={len(d22)}")
        # migrate into bot-ops progress file immediately
        save_json(os.path.join(BOTOPS, "discord_role_2022_progress.json"),
                  {"role_id": old.get("role_id", "1561013160138248395"),
                   "year": 2022, "total": len(t22),
                   "done": sorted(d22), "failed": []})
    else:
        t22, d22 = buckets.get(2022, []), set()
        log("2022 /tmp checkpoint missing, using fresh bucket")

    summary.append(assign_year(2022, 0x9B59B6, t22, d22))
    for year, color in [(2021, 0x1ABC9C), (2023, 0x2ECC71), (2024, 0xE67E22), (2025, 0x3498DB)]:
        summary.append(assign_year(year, color, buckets.get(year, []), set()))

    total_min = (time.time() - t_all) / 60
    log("=== ALL YEARS COMPLETE ===")
    for s in summary:
        log(f"  {s['year']}: total={s['total']} added={s['added']} "
            f"skipped={s['skipped_prev']} failed={s['failed']} ({s['elapsed_min']}min)")
    log(f"TOTAL elapsed: {total_min/60:.1f}h")
    print("FINAL_SUMMARY:" + json.dumps({"years": summary, "total_hours": round(total_min/60, 2)}))

if __name__ == "__main__":
    main()
