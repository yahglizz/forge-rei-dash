"""test_daycare_ads_honesty.py — the daycare must never report another business's ad numbers.

Regression guard for a real defect found 2026-08-19: daycare.env carried a real
META_ACCESS_TOKEN but no META_AD_ACCOUNT_MAP, so agency_ads.connection() reported
source="live" while agency_ads.analytics(client="daycare") matched no account and fell
back to _ACCOUNTS[0] — the AGENCY's demo account. The daycare Growth tab rendered
Bloom Dental's fabricated $3,370 spend / 117 leads / 4.99 ROAS under a green LIVE badge,
and Solomon ingested the same figures under "TODAY'S LIVE CENTER DATA".

The daycare creed: never invent a number; every metric carries its source or is Unknown.

Run: cd "forge rei" && python3 test_daycare_ads_honesty.py
"""
import unittest
from unittest import mock

import agency_ads
import daycare_growth


class DaycareAdsHonestyTest(unittest.TestCase):
    def setUp(self):
        # Hermetic: these cases model a daycare with NO Pipeboard key and an unmapped Meta
        # token. The real daycare.env is keyed for Pipeboard now, so never read it here.
        for p in (mock.patch.object(daycare_growth, "_daycare_creds", return_value={}),
                  mock.patch.dict("os.environ", {"PIPEBOARD_API_TOKEN": ""})):
            p.start()
            self.addCleanup(p.stop)

    def test_demo_account_is_never_served_as_daycare_data(self):
        """Token present, no account map -> honest not-configured, NOT Bloom Dental."""
        with mock.patch.object(agency_ads, "connection",
                               return_value={"connected": True, "hasToken": True,
                                             "source": "live", "todo": None}):
            out = daycare_growth.ads_overview()

        self.assertIsNone(out["analytics"], "daycare served fabricated ad analytics")
        self.assertFalse(out["configured"])
        self.assertFalse(out["connection"]["connected"],
                         "badge would render LIVE over fake numbers")
        self.assertEqual(out["accounts"], [])

        blob = repr(out)
        for leak in ("Bloom Dental", "Peak Fitness", "demo-bloom", "act_1001", "3370"):
            self.assertNotIn(leak, blob, "another business leaked into daycare ads: " + leak)

    def test_real_account_passes_through(self):
        """A genuinely mapped daycare account must NOT be suppressed by the guard."""
        real = {"id": "act_1175564690150627", "name": "A Touch of Blessings",
                "clientId": "daycare", "clientName": "A Touch of Blessings"}
        with mock.patch.object(agency_ads, "connection",
                               return_value={"connected": True, "source": "live"}), \
             mock.patch.object(agency_ads, "accounts", return_value={"accounts": [real]}), \
             mock.patch.object(agency_ads, "analytics",
                               return_value={"account": real, "totals": {"spend": 42}}):
            out = daycare_growth.ads_overview()

        self.assertTrue(out["configured"])
        self.assertEqual(out["analytics"]["totals"]["spend"], 42)
        self.assertEqual(out["accounts"], [real])

    def test_solomon_is_told_not_to_fabricate_when_unmapped(self):
        """The director must receive an explicit err so its no-fabrication rail fires."""
        import daycare_director
        eng = daycare_director.SolomonEngine.__new__(daycare_director.SolomonEngine)
        with mock.patch.object(agency_ads, "connection",
                               return_value={"connected": True, "source": "live"}):
            data, err = eng._gather_campaign()
        self.assertFalse(data["connected"])
        self.assertTrue(err, "no err -> the do-not-fabricate instruction never fires")
        self.assertNotIn("Bloom", repr(data))

    def test_eco_overview_never_serves_demo_concepts(self):
        """/api/daycare/eco used to return Bloom Dental's dentistry concepts under the daycare."""
        with mock.patch.object(agency_ads, "connection",
                               return_value={"connected": False, "source": "mock"}):
            out = daycare_growth.eco_overview()
        self.assertFalse(out.get("configured", True))
        self.assertEqual(out["next"], [])
        self.assertNotIn("Bloom", repr(out))

    def test_ad_concept_invented_phone_and_hours_are_flagged(self):
        """Ad copy may only carry verified phone/hours (master info). Invented ones get a flag, concept kept."""
        import daycare_ads_studio as st
        base = {"headline": "Now enrolling", "imagePrompt": "warm classroom, 1:1", "evidence": "x"}
        bad = st._concept({**base, "primaryText": "Open 24/7! Call (215) 555-0199 today."}, 0, 1, False, "")
        self.assertEqual(bad["flags"], ["unverified_phone", "unverified_hours"])
        self.assertIn("FACT CHECK", bad["evidence"])
        ok = st._concept({**base, "primaryText": "2318 Cecil B. Moore is open 24/7. Call (215) 236-5439 "
                          "or text (267) 435-3389."}, 0, 1, False, "")
        self.assertEqual(ok["flags"], [])
        self.assertNotIn("FACT CHECK", ok["evidence"])


if __name__ == "__main__":
    unittest.main()
