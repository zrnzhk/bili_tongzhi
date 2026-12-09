import unittest

from identity import normalize_uid


class UIDTests(unittest.TestCase):
    def test_long_uids_remain_exact_strings(self):
        for uid in ("3493111111111111", "9007199254740993", "123456789012345678901", "9" * 64):
            with self.subTest(uid=uid):
                self.assertEqual(normalize_uid(uid), uid)

    def test_copied_labels_whitespace_and_fullwidth_digits(self):
        for value in (" 00012342\n", "UID：12342", "ｕｉｄ　：００１２３４２", "UID:　12342　"):
            with self.subTest(value=value):
                self.assertEqual(normalize_uid(value), "12342")

    def test_space_profile_urls_preserve_uid(self):
        for value in (
            "https://space.bilibili.com/3493111111111111",
            "https://SPACE.BILIBILI.COM/3493111111111111/dynamic?spm_id_from=123#profile",
            "space.bilibili.com/3493111111111111/video",
            "UID: https://space.bilibili.com/03493111111111111/",
        ):
            with self.subTest(value=value):
                self.assertEqual(normalize_uid(value), "3493111111111111")

    def test_invalid_inputs_are_rejected(self):
        for value in (
            None, 1234, 9007199254740993.0, "", "000", "1e19", "12.3", "+1234", "12 34",
            "https://example.org/1234", "https://space.bilibili.com.example.org/1234",
            "https://space.bilibili.com@evil.example/1234", "https://user@space.bilibili.com/1234",
            "https://space.bi\nlibili.com/1234", "https://space.bilibili.com/video/1234",
            "https://space.bilibili.com/1e19", "9" * 65, "0" * 4096 + "1",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_uid(value)
