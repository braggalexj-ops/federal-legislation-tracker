"""Incremental federal legislation collector. No secrets are stored or printed."""
from __future__ import annotations
import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from zoneinfo import ZoneInfo
from xml.etree import ElementTree as ET

UTC = timezone.utc
EASTERN = ZoneInfo("America/New_York")
BASE = "https://api.congress.gov/v3"
TYPES = dict(hr="house-bill", s="senate-bill", hjres="house-joint-resolution",
             sjres="senate-joint-resolution", hconres="house-concurrent-resolution",
             sconres="senate-concurrent-resolution", hres="house-resolution",
             sres="senate-resolution")

def dump(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def stable(x):
    return hashlib.sha256(dump(x).encode()).hexdigest()

def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

def congress_for(t):
    local = t.astimezone(EASTERN)
    year = local.year
    start = year if year % 2 else year - 1
    if local < datetime(start, 1, 3, 12, tzinfo=EASTERN):
        start -= 2
    return (start - 1789) // 2 + 1

def bill_id(b):
    return f"{int(b['congress'])}/{str(b['type']).lower()}/{int(b['number'])}"

def source_url(key):
    c, typ, num = key.split("/")
    return f"https://www.congress.gov/bill/{c}th-congress/{TYPES[typ]}/{num}"

def xml_url(key):
    c, typ, n = key.split("/")
    return f"https://www.govinfo.gov/bulkdata/BILLSTATUS/{c}/{typ}/BILLSTATUS-{c}{typ}{n}.xml"

def clean(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]*>", " ", s or ""))).strip()

class FetchError(Exception):
    pass

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def redact(value, key):
    if isinstance(value,str):
        return re.sub(r"(?i)(api_key=)[^&#\s]+",r"\1REDACTED",value.replace(key,"REDACTED"))
    if isinstance(value,list): return [redact(x,key) for x in value]
    if isinstance(value,dict): return {k:redact(v,key) for k,v in value.items()
                                       if k.lower() not in ("api_key","x-api-key")}
    return value

class API:
    def __init__(self, key, budget=3400):
        self.key, self.budget, self.requests = key, budget, 0
        self.deadline = time.monotonic() + 45*60
        self.lock = threading.Lock()
        self.local = threading.local()

    def get(self, path, **params):
        if not re.fullmatch(r"[a-zA-Z0-9/-]+", path):
            raise FetchError("Invalid API path")
        url = BASE + "/" + path + "?" + urlencode({"format":"json", **params})
        # The API accepts api.data.gov's X-Api-Key header. Never follow
        # response-provided URLs with credentials; reconstruct known paths.
        for i in range(4):
            with self.lock:
                if self.requests >= self.budget or time.monotonic() >= self.deadline:
                    self.budget=self.requests
                    raise FetchError("Request budget or time limit exhausted")
                self.requests += 1
            if not hasattr(self.local, "opener"):
                self.local.opener = build_opener(NoRedirect())
            try:
                with self.local.opener.open(Request(url, headers={"X-Api-Key": self.key,
                        "User-Agent":"FederalLegislationTracker/1.0"}), timeout=25) as r:
                    return redact(json.load(r),self.key)
            except HTTPError as e:
                if e.code == 429:
                    # Stop new requests; in-flight requests may still finish.
                    with self.lock:
                        self.budget = self.requests
                    raise FetchError("Congress API rate limit; remaining work queued") from None
                if e.code not in (500, 502, 503, 504) or i == 3:
                    raise FetchError(f"Congress API HTTP {e.code}") from None
            except (TimeoutError, URLError, ValueError):
                if i == 3:
                    raise FetchError("Congress API transport or JSON error") from None
            time.sleep(2 ** i)

    def pages(self, path, field, **params):
        out, offset, seen = [], 0, set()
        warnings = []
        while True:
            page = self.get(path, limit=250, offset=offset, **params)
            rows = page.get(field)
            if not isinstance(rows, list):
                raise FetchError(f"Missing {field} list in {path}")
            fingerprint = stable(rows)
            if rows and fingerprint in seen:
                raise FetchError(f"Repeated page in {path}")
            seen.add(fingerprint)
            out.extend(rows)
            pagination = page.get("pagination") or {}
            count = pagination.get("count")
            if not rows:
                if pagination.get("next"):
                    raise FetchError(f"Empty page with continuation in {path}")
                break
            offset += len(rows)
            if not pagination.get("next") and len(rows) < 250:
                break
            if not pagination.get("next") and not rows:
                break
            if offset > 100000:
                raise FetchError("Pagination safety limit exceeded")
        if isinstance(count, int) and count != len(out):
            warnings.append(f"{path}: reported count {count}, retrieved {len(out)}")
        return out, warnings

def parse_govinfo(raw, key):
    root = ET.fromstring(raw)
    for node in root.iter():
        node.tag = node.tag.split("}")[-1]
    b = root.find("bill") if root.tag != "bill" else root
    if b is None:
        raise FetchError("GovInfo bill element absent")
    def val(node, path):
        return node.findtext(path) or ""
    congress, typ, num = key.split("/")
    if (val(b,"congress"), val(b,"type").lower(), val(b,"number")) != (congress,typ,num):
        raise FetchError("GovInfo bill identity mismatch")
    detail = {"congress": int(congress), "type":typ.upper(), "number":num,
              "title":val(b,"title"), "introducedDate":val(b,"introducedDate"),
              "policyArea":{"name":val(b,"policyArea/name")},
              "latestAction":{"actionDate":val(b,"latestAction/actionDate"),
                              "text":val(b,"latestAction/text")}}
    actions = []
    for a in b.findall("actions/item"):
        actions.append({k:val(a,k) for k in ("actionDate","actionTime","actionCode","text","type")})
    summaries = []
    for a in b.findall("summaries/summary") + b.findall("summaries/item"):
        node = a.find("text")
        content = "".join(node.itertext()) if node is not None else ""
        summaries.append({"actionDate":val(a,"actionDate"),"updateDate":val(a,"updateDate"),
                          "versionCode":val(a,"versionCode"),"text":content})
    return detail, actions, summaries

def govinfo_detail(key):
    try:
        with urlopen(Request(xml_url(key),headers={"User-Agent":"FederalLegislationTracker/1.0"}),timeout=20) as r:
            raw = r.read(20_000_001)
        if len(raw) > 20_000_000:
            raise FetchError("GovInfo XML exceeds size limit")
        return parse_govinfo(raw,key)
    except (HTTPError, URLError, TimeoutError, ET.ParseError) as e:
        raise FetchError("GovInfo bill XML unavailable or invalid") from None

def db_open(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS bills(id TEXT PRIMARY KEY, body TEXT NOT NULL, updated TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, bill_id TEXT NOT NULL, body TEXT NOT NULL,
      discovered TEXT NOT NULL, reportable INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY, seed TEXT NOT NULL, reason TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS daily_retry(id TEXT PRIMARY KEY);
    """)
    return db

def event(db,key,kind,date,identity,body,now,cutoff,known):
    eid = stable([key,kind,identity])
    reportable = int(bool(not date or date[:10]>=cutoff))
    db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?)",
        (eid,key,dump({"id":eid,"bill_id":key,"kind":kind,"date":date,**body}),now,reportable))

def normalize_summary(summaries):
    if not summaries:
        return None
    latest = max(summaries, key=lambda s:(s.get("actionDate") or "",s.get("updateDate") or ""))
    return {**latest, "text":clean(latest.get("text"))}

def seed_fingerprint(seed):
    # No update timestamp means there is no reliable cache key.
    if not seed.get("updateDate") and not seed.get("updateDateIncludingText"):
        return None
    return stable([seed.get(k) for k in ("updateDate","updateDateIncludingText","title","latestAction","introducedDate")])

def fetch_bill(api,key,seed,fallback=True):
    # Network-only part; workers never access SQLite.
    errors, warnings = [], []
    path = f"bill/{key}"
    detail = seed.copy()
    source = "Congress.gov API"
    actions, summaries, amendments, versions = None,None,None,None
    if api.requests >= api.budget:
        raise FetchError("Request budget exhausted")
    try:
        fetched=api.get(path)["bill"]
        if bill_id(fetched) != key:
            raise FetchError("Congress API bill identity mismatch")
        detail.update(fetched)
    except (FetchError, KeyError, ValueError, TypeError) as exc:
        errors.append("bill detail unavailable")
        if fallback and api.requests < api.budget:
            try:
                d, actions, summaries = govinfo_detail(key)
                detail.update(d)
                source = "GovInfo XML fallback"
            except FetchError:
                pass
    for suffix, field in (("actions","actions"),("summaries","summaries"),
                          ("amendments","amendments"),("text","textVersions")):
        if suffix == "actions" and actions is not None or suffix == "summaries" and summaries is not None:
            continue
        meta = detail.get("textVersions" if suffix=="text" else suffix)
        if isinstance(meta,dict) and meta.get("count")==0:
            if suffix=="actions": actions=[]
            elif suffix=="summaries": summaries=[]
            elif suffix=="amendments": amendments=[]
            else: versions=[]
            continue
        try:
            result,w = api.pages(f"{path}/{suffix}",field)
            warnings.extend(w)
            if suffix=="actions": actions=result
            elif suffix=="summaries": summaries=result
            elif suffix=="amendments": amendments=result
            else: versions=result
        except FetchError:
            errors.append(f"{suffix} unavailable")
    if not detail.get("title"):
        errors.append("title unavailable")
    return detail, source, actions, summaries, amendments, versions, errors, warnings

def collect_bill(api,key,seed,db,stamp,cutoff,fallback=True,fetched=None):
    old_row = db.execute("SELECT body FROM bills WHERE id=?",(key,)).fetchone()
    old = json.loads(old_row[0]) if old_row else {}
    detail, source, actions, summaries, amendments, versions, errors, warnings = (
        fetched if fetched is not None else fetch_bill(api,key,seed,fallback))
    # Store only fields needed by downstream consumers. Preserve last verified
    # data when an endpoint is temporarily unavailable, marking it as partial.
    summary = normalize_summary(summaries) if summaries is not None else old.get("summary")
    old_status = old.get("latest_action")
    current = detail.get("latestAction") or old_status
    previous_status = old.get("previous_observed_action") if current == old_status else old_status
    body = {"id":key,"title":detail.get("title") or old.get("title"),
            "introduced_date":detail.get("introducedDate") or old.get("introduced_date"),
            "policy_area":(detail.get("policyArea") or {}).get("name") or old.get("policy_area"),
            "sponsors":detail.get("sponsors",old.get("sponsors",[])),
            "latest_action":current,"previous_observed_action":previous_status,
            "summary":summary,"source":source,"url":source_url(key),
            "govinfo_url":xml_url(key),
            "amendments":amendments if amendments is not None else old.get("amendments",[]),
            "text_versions":versions if versions is not None else old.get("text_versions",[]),
            "errors":errors,"warnings":warnings,"summary_available":bool(summary and summary.get("text")),
            "seed_fingerprint":seed_fingerprint(seed),"detail_checked_at":stamp,
            "detail_status":"partial" if errors or warnings else "complete"}
    known=bool(old)
    if body["introduced_date"]:
        event(db,key,"introduction",body["introduced_date"],body["introduced_date"],
              {"title":body["title"]},stamp,cutoff,False)
    # Full action lists avoid missing multiple actions on the same day.
    for a in actions or ([] if current is None else [current]):
        date=a.get("actionDate","")
        text=clean(a.get("text"))
        if not date or not text: continue
        event(db,key,"action",date,[date,text],
            {"action":a,"previous_observed_action":old_status},stamp,cutoff,known)
    # Status-only fallback can be duplicated by slightly different official
    # wording. Both are retained; briefing should consolidate equivalent actions.
    for a in amendments or []:
        amend_id=[a.get("congress"),a.get("type"),a.get("number")]
        date=(a.get("latestAction") or {}).get("actionDate") or a.get("submittedDate") or a.get("proposedDate") or ""
        action=a.get("latestAction") or {}
        event(db,key,"amendment_record",date,[amend_id,action],
              {"amendment":a},stamp,cutoff,known)
    for v in versions or []:
        date=v.get("date") or ""
        # A publication is not necessarily a substantive change.
        event(db,key,"text_version",date,[date,v.get("type"),v.get("formats")],
              {"version":v},stamp,cutoff,known)
    if summaries is not None and summary and summary.get("text"):
        date=summary.get("updateDate") or summary.get("actionDate") or ""
        event(db,key,"summary_publication",date,[summary.get("versionCode"),summary.get("text"),date],
              {"summary_action_date":summary.get("actionDate")},stamp,cutoff,known)
    db.execute("INSERT OR REPLACE INTO bills VALUES(?,?,?)",(key,dump(body),stamp))
    if errors or warnings:
        db.execute("INSERT OR REPLACE INTO pending VALUES(?,?,?)",(key,dump(seed),"; ".join(errors+warnings)))
    else:
        db.execute("DELETE FROM pending WHERE id=?",(key,))
    db.commit()
    return body

def seed_action_date(seed):
    return (seed.get("latestAction") or {}).get("actionDate") or seed.get("introducedDate") or ""

def queue_priority(key,seed,active,cutoff,discovered):
    # Most recent legislative action first, and active Congress before historical.
    action_date = seed_action_date(seed)
    try:
        day = datetime.fromisoformat(action_date[:10]).toordinal()
    except ValueError:
        day = 0
    return (int(key.split("/")[0]) != active,
            not (action_date >= cutoff), -day, key not in discovered, key)

def event_class(e, cutoff):
    if e["kind"] == "summary_publication":
        return "administrative_summary_update"
    date = e.get("date") or ""
    if not date:
        return "undated_baseline"
    return "recent_date" if date[:10] >= cutoff else "historical_catchup"

def update_since(seed, checkpoint):
    if not checkpoint:
        return False
    for stamp in (seed.get("updateDate"),seed.get("updateDateIncludingText")):
        if not stamp:
            continue
        try:
            # Date-only timestamps cannot be ordered within the same day.
            if len(stamp)==10:
                if stamp >= checkpoint[:10]: return True
            elif datetime.fromisoformat(stamp.replace("Z","+00:00")).astimezone(UTC) > datetime.fromisoformat(checkpoint.replace("Z","+00:00")).astimezone(UTC):
                return True
        except (ValueError,TypeError):
            continue
    return False

def is_daily_target(seed, key, active, cutoff, checkpoint, prior):
    recent_dates=[(seed.get("latestAction") or {}).get("actionDate") or "",seed.get("introducedDate") or ""]
    if any(d[:10]>=cutoff for d in recent_dates):
        return True
    if update_since(seed,checkpoint):
        return True
    # A changed listing is evidence of a potentially late-published event.
    if prior and seed_fingerprint(seed) and seed_fingerprint(prior) and seed_fingerprint(seed)!=seed_fingerprint(prior):
        return True
    # Missing action/date data in the active Congress must not be silently ignored.
    if int(key.split("/")[0])==active and not any(recent_dates):
        return True
    # When first seeing an active measure after establishing a checkpoint,
    # missing update metadata makes it impossible to rule out a late update.
    if checkpoint and not prior and int(key.split("/")[0])==active and not seed_fingerprint(seed):
        return True
    return False

def run(api,db,now,lookback=7,workers=6,mode="backfill"):
    if mode not in ("daily","backfill"): raise ValueError("Unknown collection mode")
    stamp=iso(now)
    active=congress_for(now)
    last=db.execute("SELECT value FROM meta WHERE k='last_complete_listing'").fetchone()
    since=now-timedelta(days=lookback)
    if last:
        since=min(since,datetime.fromisoformat(last[0].replace("Z","+00:00"))-timedelta(days=1))
    local_cutoff=since.astimezone(EASTERN).date().isoformat()
    # Dates without times cannot establish an exact 24-hour interval.
    recent_cutoff=(now-timedelta(hours=24)).astimezone(EASTERN).date().isoformat()
    pending={r["id"]:json.loads(r["seed"]) for r in db.execute("SELECT * FROM pending")}
    seeds=dict(pending)
    pending_before=len(seeds)
    retry_ids={r["id"] for r in db.execute("SELECT id FROM daily_retry")}
    checkpoint=last[0] if last else None
    daily_cutoff=(now-timedelta(hours=48)).astimezone(EASTERN).date().isoformat()
    discovered=set()
    sources=[]
    for c in range(active,max(1,congress_for(since)-1)-1,-1):
        try:
            rows,w=api.pages(f"bill/{c}","bills",fromDateTime=iso(since),toDateTime=stamp)
            for b in rows:
                key=bill_id(b)
                if key.split("/")[1] not in TYPES: raise FetchError("Unknown measure type")
                seeds[key]=b
                discovered.add(key)
            sources.append({"congress":c,"retrieved":len(rows),"warnings":w,"ok":not w})
        except (FetchError,KeyError,ValueError,TypeError):
            sources.append({"congress":c,"ok":False,"error":"Listing incomplete or unavailable"})
    cached=set()
    daily_targets=set()
    listing_records={}
    # Publish lightweight listing metadata for every discovered or queued record;
    # this is not equivalent to full detail or action-history coverage.
    for key,seed in seeds.items():
        old_row=db.execute("SELECT body FROM bills WHERE id=?",(key,)).fetchone()
        old=json.loads(old_row[0]) if old_row else {}
        fp=seed_fingerprint(seed)
        newly_listed=bool(checkpoint and key in discovered and key not in pending and not old)
        changed_complete=bool(key not in pending and fp and old.get("seed_fingerprint") and old["seed_fingerprint"]!=fp)
        if key in retry_ids or newly_listed or changed_complete or is_daily_target(seed,key,active,daily_cutoff,checkpoint,pending.get(key)):
            daily_targets.add(key)
        if key not in pending and fp and old.get("seed_fingerprint")==fp and not old.get("errors") and not old.get("warnings"):
            cached.add(key)
        else:
            db.execute("INSERT INTO pending VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET seed=excluded.seed",
                       (key,dump(seed),"awaiting enrichment"))
        listing_records[key]={"id":key,"title":seed.get("title"),"latest_action":seed.get("latestAction"),
             "introduced_date":seed.get("introducedDate"),"update_date":seed.get("updateDate"),
             "update_date_including_text":seed.get("updateDateIncludingText"),"url":source_url(key),
             "source":"Congress.gov API listing","seen_in_current_listing":key in discovered}
        # Emit listing events using the same identity as action-history events,
        # including when the record never reaches the detail phase.
        a=seed.get("latestAction") or {}
        date=a.get("actionDate") or ""
        label=clean(a.get("text"))
        if date and label:
            event(db,key,"action",date,[date,label],
                  {"action":a,"previous_observed_action":(pending.get(key) or {}).get("latestAction") or old.get("latest_action"),"observed_from":"listing"},
                  stamp,local_cutoff,bool(old))
        if seed.get("introducedDate"):
            date=seed["introducedDate"]
            event(db,key,"introduction",date,date,{"title":seed.get("title"),"observed_from":"listing"},
                  stamp,local_cutoff,bool(old))
    db.executemany("INSERT OR IGNORE INTO daily_retry VALUES(?)",((k,) for k in daily_targets-cached))
    db.commit()
    work=sorted(((k,s) for k,s in seeds.items() if k not in cached and (mode=="backfill" or k in daily_targets)),
                key=lambda x:(x[0] not in daily_targets,queue_priority(x[0],x[1],active,recent_cutoff,discovered)))
    processed=[]
    # Bounded batches keep the latest priority records ahead of historical work.
    # Only the main thread writes snapshots/events; requests share one budget.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for offset in range(0,len(work),workers):
            if api.requests>=api.budget: break
            batch=work[offset:offset+workers]
            futures=[pool.submit(fetch_bill,api,key,seed) for key,seed in batch]
            for (key,seed),future in zip(batch,futures):
                try:
                    fetched=future.result()
                except FetchError:
                    continue
                processed.append(collect_bill(api,key,seed,db,stamp,local_cutoff,fetched=fetched))
    done={b["id"] for b in processed if not b["errors"] and not b["warnings"]}|cached
    db.executemany("DELETE FROM daily_retry WHERE id=?",((k,) for k in done))
    complete=all(s["ok"] for s in sources)
    if complete:
        db.execute("INSERT OR REPLACE INTO meta VALUES('last_complete_listing',?)",(stamp,))
    db.commit()
    latest=[json.loads(r[0]) for r in db.execute(
        "SELECT body FROM events WHERE reportable=1 AND discovered=? ORDER BY bill_id,id",(stamp,))]
    recent=[json.loads(r[0]) | {"discovered_at":r[1]} for r in db.execute(
        "SELECT body,discovered FROM events WHERE reportable=1 AND discovered>=? ORDER BY discovered,bill_id,id",
        (iso(now-timedelta(days=7)),))]
    latest=[e | {"reporting_class":event_class(e,recent_cutoff)} for e in latest]
    recent=[e | {"reporting_class":event_class(e,recent_cutoff)} for e in recent]
    waiting=[{"id":r["id"],"reason":r["reason"],"seed_title":json.loads(r["seed"]).get("title"),
              "collection_scope":"daily" if r["id"] in daily_targets else "historical_backfill"}
             for r in db.execute("SELECT * FROM pending ORDER BY id")]
    waiting_keys={r["id"] for r in waiting}
    keys={e["bill_id"] for e in recent}|set(seeds)
    bills={}
    for key in sorted(keys):
        r=db.execute("SELECT body FROM bills WHERE id=?",(key,)).fetchone()
        entry=json.loads(r[0]) if r else {}
        listing=listing_records.get(key)
        if listing:
            listing["detail_status"]="complete" if key in done else "pending"
            listing["collection_scope"]="daily" if key in daily_targets else "historical_backfill"
            if key in waiting_keys:
                # Never imply an older cached action or summary is up to date.
                if listing["latest_action"]:
                    previous=entry.get("latest_action")
                    entry["latest_action"]=listing["latest_action"]
                    if previous and previous != listing["latest_action"]:
                        entry["previous_observed_action"]=previous
                entry.update(id=key,title=listing["title"] or entry.get("title"),url=listing["url"],
                             introduced_date=listing["introduced_date"] or entry.get("introduced_date"),
                             detail_status="pending",listing_only=not bool(r))
        if entry: bills[key]=entry
    by_congress={}
    for c in sorted({int(k.split("/")[0]) for k in seeds}|{active},reverse=True):
        relevant={k for k in discovered if int(k.split("/")[0])==c}
        queued={k for k in waiting_keys if int(k.split("/")[0])==c}
        all_work={k for k in seeds if int(k.split("/")[0])==c}
        by_congress[str(c)]={"identified_in_window":len(relevant),
             "listed_titles":sum(bool(listing_records[k]["title"]) for k in relevant),
             "listed_latest_actions":sum(bool((listing_records[k]["latest_action"] or {}).get("text")) for k in relevant),
             "identified_with_complete_details":len(relevant&done),
             "cached_complete":len(all_work&cached),"pending":len(queued),
             "recent_action_date_identified":sum(seed_action_date(seeds[k])>=recent_cutoff for k in relevant),
             "recent_action_date_complete":sum(seed_action_date(seeds[k])>=recent_cutoff for k in relevant&done)}
    return {"schema_version":3,"generated_at":stamp,"window_start":iso(since),
            "collection_mode":mode,"daily_action_date_cutoff_eastern":daily_cutoff,
            "previous_listing_checkpoint":checkpoint,
            "daily_scope_coverage":{
                "target_records":len(daily_targets),
                "complete_records":len(daily_targets&done),
                "pending_records":len(daily_targets-done),
                "cached_records":len(daily_targets&cached),
                "historical_backfill_pending":len(waiting_keys-daily_targets),
                "definition":"Recent action/introduction (48-hour Eastern date buffer), later API updates, newly listed records, changed listing fingerprints, uncertain active dates, and retained daily retries, across both chambers; historical detail is deferred in daily mode."},
            "recent_action_date_cutoff_eastern":recent_cutoff,"active_congress":active,
            "listing_complete_for_requested_queries":complete,"sources":sources,
            "coverage":{"unique_updated_bills_identified":len(discovered),
                "pending_at_start":pending_before,"bills_attempted":len(processed),
                "complete_endpoint_sets":sum(not b["errors"] and not b["warnings"] for b in processed),
                "cached_complete_records":len(cached),
                "identified_with_complete_details":len(discovered&done),
                "titles_available":sum(bool(b["title"]) for b in processed),
                "official_summaries_available":sum(bool((b.get("summary") or {}).get("text")) for b in processed),
                "latest_actions_available":sum(bool((b.get("latest_action") or {}).get("text")) for b in processed),
                "new_discovery_events":len(latest),"new_introductions_detected":sum(e["kind"]=="introduction" for e in latest),
                "pending_records":len(waiting),"api_requests":api.requests},
            "coverage_by_congress":by_congress,
            "independent_verification_sources":{
                "senate_floor":"https://www.senate.gov/legislative/LIS/floor_activity/floor_activity.htm",
                "senate_votes":"https://www.senate.gov/legislative/votes_new.htm",
                "house_floor":"https://clerk.house.gov/FloorSummary",
                "house_votes":"https://clerk.house.gov/Votes",
                "daily_digest":"https://www.govinfo.gov/app/collection/crec",
                "house_schedule":"https://www.majorityleader.gov/schedule/",
                "senate_schedule":"https://www.senate.gov/legislative/schedule.htm"},
            "limitations":["Counts reflect retrieved records, not a denominator for all congressional activity.",
                "Daily mode defers older detail enrichment; a complete daily target does not establish complete seven-day or congressional coverage. Late publication and independent source gaps remain possible.",
                "Listing-level latest action is not full action history. Pending detail is not verified current; cached records reuse unchanged API update fingerprints.",
                "Recent-date grouping includes the previous Eastern calendar date; dates without times cannot prove an exact 24-hour window.",
                "Bill-level actions, metadata and amendment listings only; independently reconcile official floor activity, votes and calendars before reporting.",
                "CRS summaries may lag, and may describe an earlier version. Text version publication is not proof of substantive changes.",
                "GovInfo XML fallback enriches already identified bills; it does not independently enumerate the universe."],
            "new_events":latest,"recent_events":recent,"bills":bills,"listing_records":listing_records,"unresolved":waiting}

def write_report(report,out):
    p=out/"latest.json"
    tmp=p.with_suffix(".tmp")
    tmp.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    tmp.replace(p)
    lines=["# Legislative data feed","",f"Generated: {report['generated_at']}",
           f"Collection completed: {report.get('completed_at','Not recorded')}",
           f"Lookback start: {report['window_start']}",
           f"Listing complete for requested queries: {report['listing_complete_for_requested_queries']}","",
           "## Coverage"]
    lines += [f"- {k.replace('_',' ')}: {v}" for k,v in report["coverage"].items()]
    lines += ["","## Daily scope coverage"]
    lines += [f"- {k.replace('_',' ')}: {v}" for k,v in report.get("daily_scope_coverage",{}).items()]
    lines += ["","## Coverage by Congress"]
    for c,metrics in report.get("coverage_by_congress",{}).items():
        lines.append(f"- Congress {c}: {metrics['identified_with_complete_details']}/{metrics['identified_in_window']} identified records with complete details; {metrics['listed_latest_actions']} listing actions; {metrics['pending']} pending.")
    lines += ["","## Source queries"]
    lines += [f"- Congress {x['congress']}: {x.get('retrieved','unavailable')} records; complete={x['ok']}"
              for x in report["sources"]]
    lines += ["","## Newly detected events",""]
    by_bill={}
    for e in report["new_events"]:
        by_bill.setdefault(e["bill_id"],[]).append(e)
    for key,events in by_bill.items():
        b=report["bills"].get(key,{})
        lines += [f"### {key} — {b.get('title') or 'Title unverified'}",
                  f"Official record: {b.get('url',source_url(key))}",
                  f"Policy area: {b.get('policy_area') or 'Unverified'}",
                  f"Current action: {clean((b.get('latest_action') or {}).get('text')) or 'Unverified'}",
                  f"Previous observed action: {clean((b.get('previous_observed_action') or {}).get('text')) or 'Unverified'}"]
        summary=b.get("summary") or {}
        if summary.get("text"):
            lines.append(f"CRS summary excerpt (action date {summary.get('actionDate') or 'unknown'}): {summary['text'][:650]}"+("…" if len(summary['text'])>650 else ""))
        else:
            lines.append("Official summary not available; consult text versions in JSON.")
        for e in events:
            action = clean((e.get("action") or {}).get("text"))
            if not action and e.get("amendment"):
                a=e["amendment"]
                action=f"{a.get('type','Amendment')} {a.get('number','')} — {clean(a.get('purpose') or a.get('description'))}"
            if not action and e.get("version"):
                action=e["version"].get("type") or "Text version"
            lines.append(f"- {e['date'] or 'Unknown date'} | {e['kind']} | {e.get('reporting_class','unclassified')} | {action or e['kind']} | event {e['id'][:12]}")
        lines.append("")
    lines += ["","## Unresolved records"]+[f"- {p['id']}: {p.get('collection_scope','unclassified')} — {p['reason']}" for p in report["unresolved"]]
    lines += ["","## Independent verification (not automatically reconciled)"]
    lines += [f"- {name}: {url}" for name,url in report.get("independent_verification_sources",{}).items()]
    lines += ["","## Limitations"]+["- "+l for l in report["limitations"]]
    (out/"latest.md").write_text("\n".join(lines)+"\n",encoding="utf-8")

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--data-dir",type=Path,default=Path("data"))
    p.add_argument("--lookback",type=int,default=7)
    p.add_argument("--budget",type=int,default=3400)
    p.add_argument("--workers",type=int,default=6)
    p.add_argument("--mode",choices=("daily","backfill"),default="daily")
    args=p.parse_args()
    if not (1<=args.lookback<=60 and 1<=args.budget<=3400):
        p.error("lookback must be 1–60 and budget 1–3400")
    if not 1<=args.workers<=8: p.error("workers must be 1–8")
    secret=os.environ.get("CONGRESS_API_KEY")
    if not secret: raise SystemExit("CONGRESS_API_KEY is missing")
    args.data_dir.mkdir(parents=True,exist_ok=True)
    db=db_open(args.data_dir/"legislation.sqlite")
    try:
        report=run(API(secret,args.budget),db,datetime.now(UTC),args.lookback,args.workers,args.mode)
        report["completed_at"]=iso(datetime.now(UTC))
        write_report(report,args.data_dir)
        print(json.dumps(report["coverage"]))
        # Deliberately publish partial reports and queued work; the workflow
        # marks the run incomplete after committing useful data.
    finally:
        db.close()

if __name__=="__main__": main()
