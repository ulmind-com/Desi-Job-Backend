import unittest

from app.routers.notifications import notification_category


class NotificationCategoryTests(unittest.TestCase):
    def test_categories(self):
        for kind, expected in (
            ("application", "jobs"),
            ("status_update", "jobs"),
            ("job_update_request", "jobs"),
            ("post_reaction", "posts"),
            ("comment_mention", "mentions"),
            ("admin_broadcast", "other"),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(notification_category({"type": kind}), expected)

    def test_explicit_category(self):
        self.assertEqual(notification_category({"category": "mentions", "type": "comment"}), "mentions")


if __name__ == "__main__":
    unittest.main()
