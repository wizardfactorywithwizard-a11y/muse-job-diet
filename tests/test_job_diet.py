import sys, unittest
sys.path.insert(0, "scripts")
from job_diet import analyze, report, runs_per_day

def job(i, every="1h", body="", title="", **kw):
    d={"id":i,"title":title,"enabled":True,"execution_kind":"agent",
       "schedule":{"kind":"interval","every":every},"body":body}
    d.update(kw); return d

class T(unittest.TestCase):
    def test_runs(self):
        self.assertEqual(runs_per_day({"kind":"interval","every":"30m"}),48)
        self.assertEqual(runs_per_day({"kind":"daily"}),1)
        self.assertAlmostEqual(runs_per_day({"kind":"weekly","dow":["Mon","Thu"]}),2/7)
        self.assertEqual(runs_per_day({"kind":"runonce"}),0)
    def test_change_check_is_candidate(self):
        r=analyze({"jobs":[job("feed",body="RSSを確認して、新着がなければ何もせず静かに終了する")]})
        self.assertEqual(r["totals"]["hook_candidates"],1)
        self.assertEqual(r["totals"]["candidate_upper_per_day"],24)
    def test_protected_never_candidate(self):
        r=analyze({"jobs":[job("feed",body="RSSを確認して、新着がなければ何もせず終了する")],
          "protected":[{"id":"feed","purpose":"翌日分を見る","decision":"減らさない"}]})
        self.assertEqual(r["totals"]["hook_candidates"],0)
        self.assertEqual(r["totals"]["protected_starts_per_day"],24)
    def test_creative_not_candidate(self):
        r=analyze({"jobs":[job("diary",body="今日の日記を書いてボイス生成する")]})
        self.assertEqual(r["jobs"][0]["category"],"creative_judgment")
    def test_space_action_not_ai_start(self):
        r=analyze({"jobs":[job("s",execution_kind="space_action",body="refresh")]})
        self.assertEqual(r["totals"]["agent_starts_per_day"],0)
        self.assertEqual(r["totals"]["space_action_runs_per_day"],24)
    def test_purchase_risk_lowers_confidence(self):
        r=analyze({"jobs":[job("buy",body="APIを確認して依頼があれば発注と決済をする。無ければ何もせず終了")]})
        j=r["jobs"][0]; self.assertEqual(j["risk"],"high"); self.assertEqual(j["confidence"],"low")
        self.assertTrue(any("承認" in q for q in j["questions"]))
    def test_report_does_not_leak_body(self):
        secret="SECRET-LOOKING-VALUE-12345"
        r=analyze({"jobs":[job("feed",body=f"RSSを確認する {secret}")]})
        self.assertNotIn(secret, report(r))
    def test_disabled_and_similar(self):
        r=analyze({"jobs":[job("news-check",title="ニュース確認"),job("news-check-2",title="ニュース確認",enabled=False)]})
        self.assertEqual(r["totals"]["disabled_user_jobs"],1)
        self.assertTrue(r["similar_pairs"])
    def test_low_frequency_check_is_batchable(self):
        r=analyze({"jobs":[job("weekly",body="プランの変化を確認する",schedule={"kind":"weekly","dow":["Mon"]})]})
        self.assertEqual(r["jobs"][0]["category"],"batchable")

from job_diet import empty_starts

# The two shapes that motivated the feature, with the household details
# removed: a three-hourly news check that keeps six of eight runs, and a
# two-hourly slot check that keeps nine of twelve.
NEWS={"id":"news","title":"ニュース確認","enabled":True,"execution_kind":"agent",
 "schedule":{"kind":"interval","every":"3h","at":"2026-11-11T15:00:00"},
 "body":("新しいニュースを確認し、あれば報告する。なければ何も送らない。\n"
   "## 実行時刻のガード\n"
   "- このジョブは3時間ごとに動くが、報告対象は 6時・9時・12時・15時・18時・21時（JST）の回だけ。\n"
   "- 0時・3時の回は、確認も報告もせず、そのまま終了する。\n"
   "- 前回チェック以降（おおよそ過去3時間、朝6時の回は前夜21時以降）の新しい記事を探す。\n")}
SLOTS={"id":"slots","title":"配送枠確認","enabled":True,"execution_kind":"agent",
 "schedule":{"kind":"interval","every":"2h","at":"2026-11-30T14:00:00"},
 "body":("通常配送便の空き状況を確認して保存する。通知は一切しない。\n"
   "## 実行条件\n"
   "- Asia/Tokyo の現在時刻が偶数時（6・8・10・12・14・16・18・20・22時台）でなければ、何もせず終了する。\n"
   "- 当日と翌日の各枠（10:00-12:00、12:00-14:00、19:00-21:00）を読む。締切は表示どおりの文字列を入れる。\n"
   "- カートには絶対に触らない。\n")}

class EmptyStarts(unittest.TestCase):
    def es(self,every,body,**kw):
        return empty_starts(job("j",every=every,body=body,**kw))
    def test_news_eight_to_six(self):
        e=empty_starts(NEWS)
        self.assertEqual((e["status"],e["starts_per_day"],e["kept_per_day"],e["wasted_per_day"]),
                         ("detected",8,6.0,2.0))
        self.assertEqual(e["dropped_times"],["00:00","03:00"])
        self.assertEqual(e["proposal"]["times"],["06:00","09:00","12:00","15:00","18:00","21:00"])
    def test_slots_twelve_to_nine(self):
        e=empty_starts(SLOTS)
        self.assertEqual((e["starts_per_day"],e["kept_per_day"],e["wasted_per_week"]),(12,9.0,21))
        self.assertEqual(e["dropped_times"],["00:00","02:00","04:00"])
    def test_protected_still_gets_empty_start_finding(self):
        r=analyze({"jobs":[NEWS,SLOTS],
          "protected":[{"id":"slots","purpose":"翌日分の埋まり具合を見る","decision":"1日9回のまま減らさない"},
                       {"id":"news","purpose":"6時から21時の6回","decision":"減らさない"}]})
        self.assertEqual(r["totals"]["hook_candidates"],0)          # never "run it less"
        self.assertEqual(r["totals"]["empty_start_jobs"],2)         # but the waste shows
        self.assertEqual(r["totals"]["empty_starts_per_week"],35)
        self.assertIn("回数は変えない",report(r))
    def test_proposal_carries_the_hard_won_cautions(self):
        steps=" ".join(empty_starts(SLOTS)["proposal"]["steps"])
        for word in ("正本","早く起動","元のジョブID","承認カード","二重","元に戻す"):
            self.assertIn(word,steps)
    def test_ranges_and_days(self):
        self.assertEqual(self.es("1h","6時から21時までの回だけ実行する。")["kept_per_day"],16.0)
        self.assertEqual(self.es("1h","9時から18時未満の間だけ確認する。")["kept_per_day"],9.0)
        self.assertEqual(self.es("2h","22時から6時までは実行しない。")["kept_per_day"],7.0)
        w=self.es("3h","平日だけ実行し、土日は何もせず終了する。")
        self.assertEqual((w["days"],w["wasted_per_week"],w["proposal"]["schedule_kind"]),("weekdays",16,"weekly"))
    def test_english(self):
        e=self.es("3h","This job runs every 3 hours, but only the runs at 6, 9, 12, 15, 18 and 21 count. Skip the others.")
        self.assertEqual((e["kept_per_day"],e["dropped_times"]),(6.0,["00:00","03:00"]))
        self.assertEqual(self.es("2h","Only run at 06:00, 10:00, 14:00 and 18:00. Do nothing otherwise.")["kept_per_day"],4.0)
        b=self.es("1h","Only check between 9:00 and 17:00 on weekdays.")
        self.assertEqual((b["days"],b["kept_per_week"]),("weekdays",45))
    def test_no_false_positives(self):
        self.assertIsNone(self.es("1h","RSSを確認して新着がなければ何もせず終了する。"))
        self.assertIsNone(self.es("2h","10:00-12:00の枠だけ読む。カートには触らない。締切は14:00。"))
        self.assertIsNone(empty_starts(job("d",body="夜間は実行しない",schedule={"kind":"daily","time":"06:00"})))
        self.assertEqual(self.es("6h","0時・6時・12時・18時の回だけ実行する。")["status"],"guard_allows_all")
    def test_ambiguous_is_a_question_not_a_number(self):
        e=self.es("1h","夜間は実行しないで、静かに終了すること。")
        self.assertEqual(e["status"],"ambiguous"); self.assertNotIn("wasted_per_day",e); self.assertTrue(e["questions"])
        d=self.es("5h","6時から21時までの回だけ実行する。")   # times drift daily
        self.assertEqual(d["status"],"ambiguous")
        a=self.es("3h","5時・11時の回だけ実行する。")          # guard drops everything
        self.assertEqual(a["status"],"ambiguous")
    def test_many_jobs_caution(self):
        e=self.es("30m","9時から18時までの回だけ確認する。")
        self.assertEqual(e["proposal"]["job_count"],19); self.assertIn("caution",e["proposal"])
    def test_anchor_is_stated_when_unknown(self):
        self.assertTrue(self.es("3h","6時から21時までの回だけ実行する。")["anchor_note"])
        self.assertIsNone(empty_starts(NEWS)["anchor_note"])

if __name__=="__main__": unittest.main()
