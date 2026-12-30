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


if __name__ == "__main__":
    unittest.main()
