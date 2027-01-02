import unittest

from app.services.contact_verification import normalize_contact_phone


class ContactPhoneTests(unittest.TestCase):
    def test_supported_formats(self):
        for value, expected in (
            ("+1 (484) 747-9294", "+14847479294"),
            ("(484) 747-9294", "+14847479294"),
            ("+91 98765 43210", "+919876543210"),
            ("9876543210", "+919876543210"),
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_contact_phone(value, ["US", "IN"]), expected)

    def test_invalid_or_disallowed(self):
        for value in ("12345", "abcdefghij", "+44 20 7946 0958", "+1 000 000 0000"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_contact_phone(value, ["US", "IN"])
        with self.assertRaises(ValueError):
            normalize_contact_phone("+91 98765 43210", ["US"])


if __name__ == "__main__":
    unittest.main()
