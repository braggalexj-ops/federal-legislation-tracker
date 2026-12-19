import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from collector import API, FetchError, bill_id, congress_for, db_open, parse_govinfo, redact, run, source_url, write_report, seed_fingerprint

NOW = datetime(2026,12,19,6,tzinfo=timezone.utc)
BILL = {"congress":119,"type":"HR","number":"42","title":"Synthetic test bill",
        "latestAction":{"actionDate":"2026-12-18","text":"Referred to committee."}}
DETAIL = BILL | {"introducedDate":"2026-12-18","policyArea":{"name":"Test"}}
SUMMARY = {"actionDate":"2026-12-18","updateDate":"2026-12-18","text":"<p>Test summary.</p>"}
class FakeAPI:
    def __init__(self):
        self.requests=0
        self.budget=3400
        self.actions=[BILL["latestAction"]]
        self.fail_summaries=False
        self.fail_listing=False
    def get(self,path,**kwargs):
        self.requests+=1
        return {"bill":DETAIL}
    def pages(self,path,field,**kwargs):
        self.requests+=1
        if field=="bills":
            if self.fail_listing: raise FetchError("blocked")
            return ([BILL] if path=="bill/119" else []),[]
        if field=="actions": return self.actions,[]
        if field=="summaries":
            if self.fail_summaries: raise FetchError("blocked")
            return [SUMMARY],[]
        return [],[]

class Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=db_open(Path(self.temp.name)/"test.sqlite")
        self.api=FakeAPI()
    def tearDown(self):
        self.db.close()
        self.temp.cleanup()
    def test_rollover(self):
        self.assertEqual(congress_for(NOW),119)
        self.assertEqual(congress_for(datetime(2027,1,3,16,tzinfo=timezone.utc)),119)
        self.assertEqual(congress_for(datetime(2027,1,3,17,tzinfo=timezone.utc)),120)
    def test_types(self):
        self.assertEqual(bill_id(BILL),"119/hr/42")
        self.assertEqual(source_url("120/sjres/3"),"https://www.congress.gov/bill/120th-congress/senate-joint-resolution/3")
    def test_no_duplicate_events(self):
        first=run(self.api,self.db,NOW)
        self.assertEqual(first["coverage"]["new_introductions_detected"],1)
        self.assertEqual({x["kind"] for x in first["new_events"]},{"introduction","action","summary_publication"})
        second=run(self.api,self.db,NOW+timedelta(days=1))
        self.assertEqual(second["new_events"],[])
        self.assertEqual(len(second["recent_events"]),3)
    def test_detect_multiple_actions_same_date(self):
        run(self.api,self.db,NOW)
        self.api.actions += [{"actionDate":"2026-12-19","text":"Committee hearing."},
                             {"actionDate":"2026-12-19","text":"Reported by committee."}]
        second=run(self.api,self.db,NOW+timedelta(days=1))
        self.assertEqual(len(second["new_events"]),2)
    def test_retry_and_keep_summary(self):
        run(self.api,self.db,NOW)
        self.api.fail_summaries=True
        second=run(self.api,self.db,NOW+timedelta(days=1))
        self.assertEqual(second["coverage"]["pending_records"],1)
        self.assertEqual(second["bills"]["119/hr/42"]["summary"]["text"],"Test summary.")
        self.api.fail_summaries=False
        third=run(self.api,self.db,NOW+timedelta(days=2))
        self.assertEqual(third["coverage"]["pending_records"],0)
    def test_unavailable_listing(self):
        self.api.fail_listing=True
        r=run(self.api,self.db,NOW)
        self.assertFalse(r["listing_complete_for_requested_queries"])
        self.assertEqual(r["coverage"]["unique_updated_bills_identified"],0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM meta").fetchone()[0],0)
    def test_late_event(self):
        run(self.api,self.db,NOW)
        self.api.actions.append({"actionDate":"2026-12-16","text":"Late published event."})
        r=run(self.api,self.db,NOW+timedelta(days=1))
        self.assertEqual(r["new_events"][0]["date"],"2026-12-16")
    def test_export_valid(self):
        r=run(self.api,self.db,NOW)
        write_report(r,Path(self.temp.name))
        restored=json.loads((Path(self.temp.name)/"latest.json").read_text())
        self.assertEqual(restored,r)
    def test_pagination(self):
        api=API("fixture")
        calls=[]
        def fake(path,**params):
            calls.append(params["offset"])
            if params["offset"]==0:
                return {"bills":[{"number":n} for n in range(250)],"pagination":{"count":251,"next":"ignored"}}
            return {"bills":[{"number":250}],"pagination":{"count":251}}
        api.get=fake
        rows,w=api.pages("bill/119","bills")
        self.assertEqual(calls,[0,250]); self.assertEqual(len(rows),251); self.assertEqual(w,[])
    def test_pagination_count_mismatch(self):
        api=API("fixture")
        api.get=lambda *a,**k:{"bills":[{"number":1}],"pagination":{"count":2}}
        self.assertTrue(api.pages("bill/119","bills")[1])
    def test_govinfo_xml(self):
        x=b"""<billStatus><bill><congress>119</congress><type>HR</type><number>42</number>
        <title>Synthetic test</title><introducedDate>2026-12-18</introducedDate>
        <actions><item><actionDate>2026-12-18</actionDate><text>Referred</text></item></actions>
        <summaries><summary><text>&lt;p&gt;Example&lt;/p&gt;</text></summary></summaries></bill></billStatus>"""
        detail,actions,summaries=parse_govinfo(x,"119/hr/42")
        self.assertEqual(detail["title"],"Synthetic test")
        self.assertEqual(actions[0]["text"],"Referred")
        self.assertEqual(summaries[0]["text"],"<p>Example</p>")
    def test_redaction(self):
        self.assertEqual(redact({"url":"?api_key=secret&x=1","api_key":"secret","s":"secret"},"secret"),
                         {"url":"?api_key=REDACTED&x=1","s":"REDACTED"})

class PriorityAPI:
    def __init__(self,budget=100):
        self.requests=0
        self.budget=budget
        self.calls=[]
        self.rows=[
            {"congress":118,"type":"HR","number":"1","title":"Old Congress","updateDate":"2026-12-19","latestAction":{"actionDate":"2024-12-18","text":"Old action"}},
            {"congress":119,"type":"HR","number":"1","title":"Older active measure","updateDate":"2026-12-19","latestAction":{"actionDate":"2026-12-12","text":"Earlier action"}},
            {"congress":119,"type":"S","number":"2","title":"Newer active measure","updateDate":"2026-12-19","introducedDate":"2026-12-18","latestAction":{"actionDate":"2026-12-19","text":"New action"}}]
    def request(self,path):
        if self.requests>=self.budget: raise FetchError("budget")
        self.requests+=1
        self.calls.append(path)
    def get(self,path,**kwargs):
        self.request(path)
        return {"bill":next(r for r in self.rows if bill_id(r)==path[5:])}
    def pages(self,path,field,**kwargs):
        self.request(path)
        if field=="bills":
            return [r for r in self.rows if str(r["congress"])==path.split("/")[-1]],[]
        if field=="actions":
            return [next(r for r in self.rows if bill_id(r)==path[5:].rsplit("/",1)[0])["latestAction"]],[]
        return [],[]

class PriorityTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=db_open(Path(self.temp.name)/"test.sqlite")
    def tearDown(self):
        self.db.close()
        self.temp.cleanup()
    def test_priority_and_listing_coverage_under_budget(self):
        api=PriorityAPI(budget=7)
        r=run(api,self.db,NOW,workers=1)
        self.assertEqual(api.calls[:3],["bill/119","bill/118","bill/119/s/2"])
        self.assertEqual(r["coverage_by_congress"]["119"]["identified_in_window"],2)
        self.assertEqual(r["coverage_by_congress"]["119"]["identified_with_complete_details"],1)
        self.assertEqual(r["coverage_by_congress"]["119"]["listed_latest_actions"],2)
        self.assertEqual(r["coverage"]["pending_records"],2)
        self.assertEqual(r["bills"]["119/hr/1"]["detail_status"],"pending")
        self.assertTrue(r["bills"]["119/hr/1"]["listing_only"])
        self.assertEqual(r["coverage"]["new_introductions_detected"],1)
        self.assertEqual({e["reporting_class"] for e in r["new_events"]},{"recent_date","historical_catchup"})
    def test_cache_and_changed_record(self):
        first=PriorityAPI()
        r=run(first,self.db,NOW,workers=1)
        self.assertEqual(r["coverage"]["complete_endpoint_sets"],3)
        second=PriorityAPI()
        r=run(second,self.db,NOW+timedelta(days=1),workers=1)
        self.assertEqual(second.calls,["bill/119","bill/118"])
        self.assertEqual(r["coverage"]["cached_complete_records"],3)
        self.assertEqual(r["coverage"]["identified_with_complete_details"],3)
        self.assertEqual(r["new_events"],[])
        third=PriorityAPI()
        third.rows[-1]["updateDate"]="2026-12-20"
        third.rows[-1]["latestAction"]={"actionDate":"2026-12-20","text":"Passed Senate"}
        r=run(third,self.db,NOW+timedelta(days=2),workers=1)
        self.assertEqual(r["coverage"]["cached_complete_records"],2)
        self.assertEqual(r["coverage"]["complete_endpoint_sets"],1)
        self.assertEqual(r["bills"]["119/s/2"]["previous_observed_action"]["text"],"New action")
        self.assertEqual(len(r["new_events"]),1)
    def test_pending_not_lost_and_retried(self):
        run(PriorityAPI(budget=7),self.db,NOW,workers=1)
        api=PriorityAPI()
        r=run(api,self.db,NOW+timedelta(days=1),workers=1)
        self.assertEqual(r["coverage"]["pending_at_start"],2)
        self.assertEqual(r["coverage"]["pending_records"],0)
        self.assertEqual(r["coverage"]["cached_complete_records"],1)
        self.assertEqual(r["new_events"],[])
    def test_no_cache_without_timestamp(self):
        self.assertIsNone(seed_fingerprint({"latestAction":{}}))
    def test_parallel_network_single_writer(self):
        r=run(PriorityAPI(),self.db,NOW,workers=3)
        self.assertEqual(r["coverage"]["complete_endpoint_sets"],3)
        self.assertEqual(r["coverage"]["pending_records"],0)
        self.assertEqual(len({e["id"] for e in r["new_events"]}),len(r["new_events"]))

class DailyScopeTests(unittest.TestCase):
    setUp=PriorityTests.setUp
    tearDown=PriorityTests.tearDown
    def test_daily_defers_history_without_losing_listing(self):
        api=PriorityAPI()
        r=run(api,self.db,NOW,workers=1,mode="daily")
        self.assertEqual(r["daily_scope_coverage"]["target_records"],1)
        self.assertEqual(r["daily_scope_coverage"]["complete_records"],1)
        self.assertEqual(r["daily_scope_coverage"]["historical_backfill_pending"],2)
        self.assertEqual(r["coverage"]["unique_updated_bills_identified"],3)
        self.assertNotIn("bill/118/hr/1",api.calls)
        self.assertNotIn("bill/119/hr/1",api.calls)
        self.assertEqual(r["listing_records"]["118/hr/1"]["collection_scope"],"historical_backfill")
        self.assertEqual(self.db.execute("SELECT count(*) FROM pending").fetchone()[0],2)
    def test_late_update_and_historical_backfill(self):
        api=PriorityAPI()
        for row in api.rows: row["updateDate"]="2026-12-18T03:00:00Z"
        run(api,self.db,NOW,workers=1,mode="daily")
        api=PriorityAPI()
        for row in api.rows: row["updateDate"]="2026-12-18T03:00:00Z"
        api.rows[0]["updateDate"]="2026-12-19T07:00:00Z"
        r=run(api,self.db,NOW+timedelta(hours=2),workers=1,mode="daily")
        self.assertIn("bill/118/hr/1",api.calls)
        self.assertNotIn("bill/119/hr/1",api.calls)
        self.assertEqual(r["daily_scope_coverage"]["complete_records"],2)
        self.assertEqual(r["daily_scope_coverage"]["historical_backfill_pending"],1)
        r=run(api,self.db,NOW+timedelta(hours=4),workers=1,mode="backfill")
        self.assertEqual(r["coverage"]["pending_records"],0)
    def test_daily_retry_survives_aging_out(self):
        api=PriorityAPI(budget=3)
        for row in api.rows: row["updateDate"]="2026-12-18T03:00:00Z"
        r=run(api,self.db,NOW,workers=1,mode="daily")
        self.assertEqual(r["daily_scope_coverage"]["pending_records"],1)
        second=PriorityAPI()
        for row in second.rows: row["updateDate"]="2026-12-18T03:00:00Z"
        r=run(second,self.db,NOW+timedelta(days=5),workers=1,mode="daily")
        self.assertIn("bill/119/s/2",second.calls)
        self.assertEqual(r["daily_scope_coverage"]["pending_records"],0)
        self.assertEqual(r["daily_scope_coverage"]["historical_backfill_pending"],2)

if __name__=="__main__": unittest.main()
