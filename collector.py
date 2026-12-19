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
        self.opener = build_opener(NoRedirect())

    def get(self, path, **params):
        if not re.fullmatch(r"[a-zA-Z0-9/-]+", path):
            raise FetchError("Invalid API path")
        url = BASE + "/" + path + "?" + urlencode({"format":"json", **params})
        # The API accepts api.data.gov's X-Api-Key header. Never follow
        # response-provided URLs with credentials; reconstruct known paths.
        for i in range(4):
            if self.requests >= self.budget or time.monotonic() >= self.deadline:
                self.budget=self.requests
                raise FetchError("Request budget or time limit exhausted")
            self.requests += 1
            try:
                with self.opener.open(Request(url, headers={"X-Api-Key": self.key,
                        "User-Agent":"FederalLegislationTracker/1.0"}), timeout=25) as r:
                    return redact(json.load(r),self.key)
            except HTTPError as e:
                if e.code not in (429, 500, 502, 503, 504) or i == 3:
                    raise FetchError(f"Congress API HTTP {e.code}") from None
                if e.code == 429:
                    # Do not spend the remaining budget fighting the hourly limit.
                    self.budget = self.requests
                    raise FetchError("Congress API rate limit; remaining work queued") from None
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

def collect_bill(api,key,seed,db,stamp,cutoff,fallback=True):
    old_row = db.execute("SELECT body FROM bills WHERE id=?",(key,)).fetchone()
    old = json.loads(old_row[0]) if old_row else {}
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
    # Store only fields needed by downstream consumers. Preserve last verified
    # data when an endpoint is temporarily unavailable, marking it as partial.
    summary = normalize_summary(summaries) if summaries is not None else old.get("summary")
    old_status = old.get("latest_action")
    current = detail.get("latestAction") or old_status
    body = {"id":key,"title":detail.get("title") or old.get("title"),
            "introduced_date":detail.get("introducedDate") or old.get("introduced_date"),
            "policy_area":(detail.get("policyArea") or {}).get("name") or old.get("policy_area"),
            "sponsors":detail.get("sponsors",old.get("sponsors",[])),
            "latest_action":current,"previous_observed_action":old_status,
            "summary":summary,"source":source,"url":source_url(key),
            "govinfo_url":xml_url(key),
            "amendments":amendments if amendments is not None else old.get("amendments",[]),
            "text_versions":versions if versions is not None else old.get("text_versions",[]),
            "errors":errors,"warnings":warnings,"summary_available":bool(summary and summary.get("text"))}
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

def run(api,db,now,lookback=7):
    stamp=iso(now)
    last=db.execute("SELECT value FROM meta WHERE k='last_complete_listing'").fetchone()
    since=now-timedelta(days=lookback)
    if last:
        since=min(since,datetime.fromisoformat(last[0].replace("Z","+00:00"))-timedelta(days=1))
    local_cutoff=since.astimezone(EASTERN).date().isoformat()
    seeds={r["id"]:json.loads(r["seed"]) for r in db.execute("SELECT * FROM pending")}
    pending_before=len(seeds)
    discovered=set()
    sources=[]
    for c in range(congress_for(since)-1,congress_for(now)+1):
        if c<1: continue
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
    # Queue all identified records before enrichment: a crash cannot lose them.
    for key,seed in seeds.items():
        db.execute("INSERT OR IGNORE INTO pending VALUES(?,?,?)",(key,dump(seed),"awaiting enrichment"))
    db.commit()
    processed=[]
    for key,seed in sorted(seeds.items(),key=lambda x:(x[0] not in discovered, x[0])):
        if api.requests>=api.budget: break
        try:
            processed.append(collect_bill(api,key,seed,db,stamp,local_cutoff))
        except FetchError:
            break
    complete=all(s["ok"] for s in sources)
    if complete:
        db.execute("INSERT OR REPLACE INTO meta VALUES('last_complete_listing',?)",(stamp,))
    db.commit()
    # Preserve a rolling feed of recent discoveries so delayed daily briefings
    # can catch up even if they miss one GitHub run.
    latest=[json.loads(r[0]) for r in db.execute(
        "SELECT body FROM events WHERE reportable=1 AND discovered=? ORDER BY bill_id,id",(stamp,))]
    recent=[json.loads(r[0]) | {"discovered_at":r[1]} for r in db.execute(
        "SELECT body,discovered FROM events WHERE reportable=1 AND discovered>=? ORDER BY discovered,bill_id,id",
        (iso(now-timedelta(days=7)),))]
    waiting=[{"id":r["id"],"reason":r["reason"],"seed_title":json.loads(r["seed"]).get("title")}
             for r in db.execute("SELECT * FROM pending ORDER BY id")]
    keys={e["bill_id"] for e in recent}|set(seeds)
    bills={}
    for key in sorted(keys):
        r=db.execute("SELECT body FROM bills WHERE id=?",(key,)).fetchone()
        if r: bills[key]=json.loads(r[0])
    return {"schema_version":1,"generated_at":stamp,"window_start":iso(since),
            "listing_complete_for_requested_queries":complete,"sources":sources,
            "coverage":{"unique_updated_bills_identified":len(discovered),
                "pending_at_start":pending_before,"bills_attempted":len(processed),
                "complete_endpoint_sets":sum(not b["errors"] and not b["warnings"] for b in processed),
                "titles_available":sum(bool(b["title"]) for b in processed),
                "official_summaries_available":sum(bool((b.get("summary") or {}).get("text")) for b in processed),
                "latest_actions_available":sum(bool((b.get("latest_action") or {}).get("text")) for b in processed),
                "new_discovery_events":len(latest),"new_introductions_detected":sum(e["kind"]=="introduction" for e in latest),
                "pending_records":len(waiting),"api_requests":api.requests},
            "limitations":["Counts reflect retrieved records, not a denominator for all congressional activity.",
                "Bill-level actions, metadata and amendment listings only; individual amendment histories, roll-call totals, floor schedules and full-text diffs require supplementary sources.",
                "CRS summaries may lag, and may describe an earlier version. Text version publication is not proof of substantive changes.",
                "GovInfo XML fallback enriches already identified bills; it does not independently enumerate the universe."],
            "new_events":latest,"recent_events":recent,"bills":bills,"unresolved":waiting}

def write_report(report,out):
    p=out/"latest.json"
    tmp=p.with_suffix(".tmp")
    tmp.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    tmp.replace(p)
    lines=["# Legislative data feed","",f"Generated: {report['generated_at']}",
           f"Lookback start: {report['window_start']}",
           f"Listing complete for requested queries: {report['listing_complete_for_requested_queries']}","",
           "## Coverage"]
    lines += [f"- {k.replace('_',' ')}: {v}" for k,v in report["coverage"].items()]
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
            lines.append(f"- {e['date'] or 'Unknown date'} | {e['kind']} | {action or e['kind']} | event {e['id'][:12]}")
        lines.append("")
    lines += ["","## Unresolved records"]+[f"- {p['id']}: {p['reason']}" for p in report["unresolved"]]
    lines += ["","## Limitations"]+["- "+l for l in report["limitations"]]
    (out/"latest.md").write_text("\n".join(lines)+"\n",encoding="utf-8")

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--data-dir",type=Path,default=Path("data"))
    p.add_argument("--lookback",type=int,default=7)
    p.add_argument("--budget",type=int,default=3400)
    args=p.parse_args()
    if not (1<=args.lookback<=60 and 1<=args.budget<=3400):
        p.error("lookback must be 1–60 and budget 1–3400")
    secret=os.environ.get("CONGRESS_API_KEY")
    if not secret: raise SystemExit("CONGRESS_API_KEY is missing")
    args.data_dir.mkdir(parents=True,exist_ok=True)
    db=db_open(args.data_dir/"legislation.sqlite")
    try:
        report=run(API(secret,args.budget),db,datetime.now(UTC),args.lookback)
        write_report(report,args.data_dir)
        print(json.dumps(report["coverage"]))
        # Deliberately publish partial reports and queued work; the workflow
        # marks the run incomplete after committing useful data.
    finally:
        db.close()

if __name__=="__main__": main()
