"""CC-128 review L1 and L3: DeveloperGate.sign signs the auto-deploy switch row. Fixture secrets only."""
import hashlib
import hmac
import unittest

from ccd import security

SECRET = "fixture-" + "s" * 35


class SignTests(unittest.TestCase):
    def setUp(self):
        self.gate = security.DeveloperGate(SECRET)

    def test_it_is_the_hmac_of_the_message_under_the_secret_with_its_own_domain(self):
        want = hmac.new(SECRET.encode(), b"ccd-sign\0" + b"auto-deploy|1|on|jay|10", hashlib.sha256).hexdigest()
        self.assertEqual(self.gate.sign("auto-deploy|1|on|jay|10"), want)

    def test_it_is_stable_hex_and_never_holds_the_secret(self):
        sig = self.gate.sign("m")
        self.assertEqual(sig, self.gate.sign("m"))
        self.assertRegex(sig, r"^[0-9a-f]{64}$")
        self.assertNotIn(SECRET, sig)

    def test_another_message_or_another_secret_gives_another_signature(self):
        self.assertNotEqual(self.gate.sign("a"), self.gate.sign("b"))
        self.assertNotEqual(self.gate.sign("a"), security.DeveloperGate("other-" + "t" * 37).sign("a"))

    def test_it_is_not_the_session_key_for_the_same_text(self):
        # Separate domains: a signed message can never double as a session id's key.
        self.assertNotEqual(self.gate.sign("abc"), self.gate._key("abc"))

    def test_only_str_is_signed(self):
        for bad in (b"auto-deploy", 5, None, ["a"], bytearray(b"a")):
            with self.subTest(bad=bad), self.assertRaises(TypeError):
                self.gate.sign(bad)


if __name__ == "__main__":
    unittest.main()
