import unittest

from app.services.job_casing import normalize_job_copy, normalize_job_description, normalize_job_title
from app.services.job_text import format_job_text


class JobCasingTests(unittest.TestCase):
    def test_title_from_client_examples(self):
        self.assertEqual(normalize_job_title("*HIRING – DAY/NIGHT SHIFT GAS STATION EMPLOYEE*"),
                         "Hiring – Day/Night Shift Gas Station Employee")
        self.assertEqual(normalize_job_title("Crown Fish & Chicken hiring in Piscataway"),
                         "Crown Fish & Chicken Hiring In Piscataway")
        self.assertEqual(normalize_job_title("An Indian restaurant is hiring a Experienced Food Runner and a Waiter."),
                         "An Indian Restaurant Is Hiring A Experienced Food Runner And A Waiter.")
        self.assertEqual(normalize_job_title("*HIRING – DAY/NIGHT SHIFT GAS STATION EMPLOYEE*"),
                         "Hiring – Day/Night Shift Gas Station Employee")
        self.assertEqual(normalize_job_title("**Senior RN**"), "Senior RN")

    def test_acronyms_and_brands(self):
        self.assertEqual(normalize_job_title("CDL DRIVER IN NJ"), "CDL Driver In NJ")
        self.assertEqual(normalize_job_title("Senior iOS Developer at McDonald's"),
                         "Senior iOS Developer At McDonald's")
        self.assertEqual(normalize_job_title("RN in New York, NY"), "RN In New York, NY")

    def test_description_preserves_structure_contacts_and_acronyms(self):
        text = "REQUIREMENTS\n- VALID CDL REQUIRED. APPLY TODAY!\n\nEMAIL HR@EXAMPLE.COM"
        self.assertEqual(normalize_job_description(text),
                         "Requirements\n- Valid CDL required. Apply today!\n\nEmail HR@EXAMPLE.COM")
        self.assertEqual(normalize_job_description("We need a CDL driver. Contact HR."),
                         "We need a CDL driver. Contact HR.")
        self.assertEqual(normalize_job_description("VISIT https://example.com/Apply TODAY"),
                         "Visit https://example.com/Apply today")

    def test_partial_updates_and_idempotence(self):
        fields = {"title": "GAS STATION CASHIER", "description": "WE ARE HIRING TODAY.",
                  "requirements": ["VALID CDL REQUIRED"], "company": "ACME LLC"}
        normalized = normalize_job_copy(fields)
        self.assertEqual(normalized["company"], "ACME LLC")
        self.assertEqual(normalized["requirements"], ["Valid CDL required"])
        self.assertEqual(normalize_job_copy(normalized), normalized)
        self.assertEqual(normalize_job_copy({"status": "active"}), {"status": "active"})

    def test_legacy_public_copy_even_when_optional_formatting_disabled(self):
        job = {"title": "GAS STATION CASHIER", "description": "WE ARE HIRING TODAY."}
        for enabled in (False, True):
            result = format_job_text(job, {"normalize_job_text": enabled})
            self.assertEqual(result["title"], "Gas Station Cashier")
            self.assertEqual(result["description"], "We are hiring today.")
        self.assertEqual(job["title"], "GAS STATION CASHIER")
