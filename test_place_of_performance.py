"""The contracting office's state must never be reported or scored as the place of performance."""
import importlib
import unittest

import sam_common as common

SCANNERS = ("script", "script_pest")
FORT_GIBSON = {
    "noticeId": "fg", "title": "Grounds Maintenance Services, Ft Gibson National Cemetery",
    "fullParentPathName": "VETERANS AFFAIRS, DEPARTMENT OF.NATIONAL CEMETERY ADMIN (36C786)",
    "naicsCode": "561730", "active": "Yes", "officeAddress": {"city": "TRIANGLE", "state": "VA", "zipcode": "22172"},
    "placeOfPerformance": {"city": {"code": "26700", "name": "Fort Gibson"}, "state": {"code": "OK", "name": "Oklahoma"},
                           "country": {"code": "USA", "name": "UNITED STATES"}},
}


class PlaceOfPerformanceTests(unittest.TestCase):
    @staticmethod
    def tier(module, state):
        return next(b for b, states in module.HOME_REGION_TIERS.items() if state in states)

    def each(self, **changes):
        for name in SCANNERS:
            module = importlib.import_module(name)
            opp = module.normalize({**FORT_GIBSON, **changes})
            module.add_structural_reasons(opp)
            with self.subTest(scanner=name):
                yield module, opp

    def test_fort_gibson_is_oklahoma_not_virginia(self):
        for module, opp in self.each():
            self.assertEqual(module.get_location_label(opp), "Fort Gibson, OK")
            self.assertEqual(module.home_region_boost(opp), (module.OUT_OF_REGION_PENALTY, "OK"))
            self.assertFalse([w for w in opp.why_matched if "VA" in w])

    def test_real_virginia_work_keeps_its_boost(self):
        pop = {"city": {"name": "Quantico"}, "state": {"code": "VA"}, "country": {"code": "USA"}}
        for module, opp in self.each(placeOfPerformance=pop):
            self.assertEqual(module.get_location_label(opp), "Quantico, VA")
            self.assertEqual(module.home_region_boost(opp), (self.tier(module, "VA"), "VA"))

    def test_missing_place_is_labeled_and_office_is_not_scored(self):
        for pop in (None, {}, []):
            for module, opp in self.each(placeOfPerformance=pop):
                opp.description_text = "The VA requires services. VA , VA Form 10-10. Department of Veterans Affairs, VA facility"
                self.assertEqual(module.get_location_label(opp),
                                 "Place of performance not stated (contracting office: VA)")
                self.assertEqual(module.home_region_boost(opp), (0.0, None))

    def test_missing_place_can_use_a_state_named_in_the_text(self):
        for module, opp in self.each(placeOfPerformance=None, title="Pest control, Raleigh, NC 27601"):
            self.assertEqual(module.home_region_boost(opp), (self.tier(module, "NC"), "NC"))

    def test_multi_site_and_overseas(self):
        sites = [{"city": {"name": "Tulsa"}, "state": {"code": "OK"}}, {"city": {"name": "Dunn"}, "state": {"name": "North Carolina"}}]
        for module, opp in self.each(placeOfPerformance=sites):
            self.assertEqual(module.get_location_label(opp), "Tulsa, OK; Dunn, NC")
            self.assertEqual(module.home_region_boost(opp), (self.tier(module, "NC"), "NC"))
        nepal = {"city": {"name": "Kathmandu"}, "country": {"code": "NPL", "name": "NEPAL"}}
        for module, opp in self.each(placeOfPerformance=nepal):
            self.assertEqual(module.get_location_label(opp), "Kathmandu, NEPAL")
            self.assertEqual(module.home_region_boost(opp), (0.0, None))

    def test_text_match_ignores_bare_codes_and_west_virginia(self):
        self.assertEqual(common.states_in_text("VA hospital value and grand total", ["VA", "ND", "CO"]), [])
        self.assertEqual(common.states_in_text("Beckley, West Virginia", ["VA", "WV"]), ["WV"])
        self.assertEqual(common.states_in_text("Triangle, VA 22172", ["VA"]), ["VA"])

    def test_inspection_scanner_does_not_boost_from_office(self):
        module = importlib.import_module("script_inspection_oilgas")
        opp = module.normalize({**FORT_GIBSON, "placeOfPerformance": None})
        self.assertEqual(module.home_region_boost(opp), (0.0, None))

    def test_catholic_report_tags_nc_by_work_location_only(self):
        module = importlib.import_module("script_catholic_southeast")
        nc_office = {"city": "FORT BRAGG", "state": "NC"}

        def scoped(**changes):
            opp = module.normalize({**FORT_GIBSON, **changes})
            keep, reason = module.include_by_scope(opp)
            return opp, keep, reason

        opp, keep, reason = scoped(officeAddress=nc_office)
        self.assertTrue(keep)  # still listed: the NC sweep includes NC offices
        self.assertFalse(opp.is_nc)
        self.assertEqual(module.region_tag(opp), "NC office")
        self.assertIn("place of performance: OK", reason)
        self.assertTrue(module.get_location_label(opp).startswith("Fort Gibson, OK"))

        in_nc = {"city": {"name": "Dunn"}, "state": {"code": "NC"}, "country": {"code": "USA"}}
        opp, keep, _ = scoped(placeOfPerformance=in_nc)
        self.assertTrue(keep and opp.is_nc)
        self.assertEqual(module.region_tag(opp), "NC")

        opp, keep, _ = scoped(officeAddress=nc_office, placeOfPerformance=None)
        self.assertTrue(keep)
        self.assertFalse(opp.is_nc)
        self.assertFalse(scoped()[1])  # Virginia office, Oklahoma work, no Catholic keyword

    def test_every_report_names_the_office_when_place_is_missing(self):
        for name in SCANNERS + ("script_usace_asia", "script_inspection_oilgas", "script_catholic_southeast"):
            module = importlib.import_module(name)
            with self.subTest(scanner=name):
                opp = module.normalize({**FORT_GIBSON, "placeOfPerformance": None})
                self.assertEqual(module.get_location_label(opp),
                                 "Place of performance not stated (contracting office: VA)")

    def test_e2_team_report_uses_place_of_performance(self):
        module = importlib.import_module("script_e2_sdvosb")
        self.assertEqual(module.normalize(FORT_GIBSON)["states"], ["OK"])
        self.assertEqual(module.normalize(FORT_GIBSON)["location"], "Fort Gibson, OK, USA")
        self.assertEqual(module.normalize({**FORT_GIBSON, "placeOfPerformance": None})["location"],
                         "Place of performance not provided")


if __name__ == "__main__":
    unittest.main()
