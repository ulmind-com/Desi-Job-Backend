import unittest
from app.services.job_visuals import CATALOG, resolve_visual_style, style_choices


class JobVisualTests(unittest.TestCase):
    def test_catalog_and_category_selection(self):
        choices = style_choices()
        self.assertEqual(len({c["key"] for c in choices}), len(choices))
        self.assertTrue(all(s["symbols"] for s in CATALOG))
        food = resolve_visual_style({"title": "Chef wanted"}, {"name": "Restaurant", "icon": "Utensils"})
        self.assertIn("ChefHat", [s["name"] for s in food["symbols"]])
        fuel = resolve_visual_style({"title": "Cashier"}, {"name": "Store", "visual_style_key": "Fuel"})
        self.assertEqual(fuel["symbols"][0]["name"], "Fuel")
        unknown = resolve_visual_style({"title": "Specialist"}, {"name": "Other", "icon": "Briefcase"})
        self.assertEqual(unknown["symbols"], [])

    def test_legacy_category_without_icon(self):
        visual = resolve_visual_style({"title": "Plumber needed", "category": "Pipe fitting"}, None)
        self.assertIn("Droplets", [s["name"] for s in visual["symbols"]])
