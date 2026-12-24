import datetime as dt
import unittest
from monitor_health import evaluate

NOW = dt.datetime(2026, 12, 24, 15, tzinfo=dt.timezone.utc)
def at(hours=0, minutes=0):
    return (NOW - dt.timedelta(hours=hours, minutes=minutes)).isoformat()
def health(run="1", rss=1, gen=1, failed=0):
    return {"run_id":run,"run_attempt":"1","last_rss_success_at":at(rss),
            "last_site_generation_success_at":at(minutes=gen),"failed_feeds":failed,
            "successful_feeds": 509-failed,"target_feeds":509,"unavailable_feeds":0}
def good_proof(conclusion="success"):
    return {"conclusion":conclusion,"status":"completed","completed_at":at(minutes=1)}
def request(key="old", hours=5):
    return {"requested_at":at(hours),"incident_key":key}

class Tests(unittest.TestCase):
    def check(self,a,b=None,r=None,runs=None,proofs=None):
        return evaluate(NOW,a,a if b is None else b,r or request(), [] if runs is None else runs,
                        proofs if proofs is not None else {("1","1"):good_proof(),("2","1"):good_proof()})
    def test_normal(self):
        x=self.check(health());self.assertEqual(x["severity"],"healthy");self.assertFalse(x["recovery_eligible"])
    def test_partial_errors_not_recovery(self):
        x=self.check(health(failed=2));self.assertEqual(x["severity"],"degraded");self.assertFalse(x["recovery_eligible"])
    def test_stale_four_hour_recovery(self):
        a=health(rss=4);x=self.check(a);self.assertTrue(x["recovery_eligible"]);self.assertEqual(x["incident_key"],"rss:"+a["last_rss_success_at"])
    def test_six_hour_alert(self):
        self.assertEqual(self.check(health(rss=6))["severity"],"critical")
    def test_cooldown_and_same_incident(self):
        a=health(rss=6);self.assertFalse(self.check(a,r=request(hours=3))["recovery_eligible"])
        self.assertFalse(self.check(a,r=request("rss:"+a["last_rss_success_at"]))["recovery_eligible"])
    def test_running_job(self):
        a=health(rss=6);x=self.check(a,runs=[{"id":1,"path":".github/workflows/update.yml","status":"queued"}]);self.assertFalse(x["recovery_eligible"])
    def test_unchecked_live(self):
        a=health(rss=6);x=evaluate(NOW,a,None,request(),[],{("1","1"):good_proof()});self.assertFalse(x["recovery_eligible"])
    def test_mismatch_grace(self):
        b=health("2",gen=1);a=health("1",gen=20);self.assertFalse(self.check(a,b)["recovery_eligible"])
        a=health("1",gen=31);self.assertTrue(self.check(a,b)["recovery_eligible"])
    def test_failed_verification(self):
        a=health(gen=40)
        recent=good_proof("failure");self.assertFalse(self.check(a,proofs={("1","1"):recent})["recovery_eligible"])
        old={**recent,"completed_at":at(minutes=30)}
        x=self.check(a,proofs={("1","1"):old});self.assertTrue(x["recovery_eligible"]);self.assertEqual(x["incident_key"],"pages:1:1")
    def test_skipped_not_success(self):
        x=self.check(health(),proofs={("1","1"):good_proof("skipped")});self.assertEqual(x["severity"],"unknown")
    def test_future_timestamp(self):
        a=health(rss=-1);self.assertFalse(self.check(a)["recovery_eligible"])
    def test_unknown_run_list(self):
        a=health(rss=6);x=evaluate(NOW,a,a,request(),None,{("1","1"):good_proof()});self.assertFalse(x["recovery_eligible"])

if __name__=="__main__":
    unittest.main()
