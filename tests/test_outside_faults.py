"""Which failure output the gates may take for an outside fault, using lines from real failures."""
import unittest

from org.metadatacenter.outside_faults import outside_fault


class OutsideFaultTest(unittest.TestCase):
    def test_the_failures_of_the_3_0_5_release_are_outside_faults(self):
        for text in (
            # GitHub's service, before cedar-cli's macOS tests ran.
            "##[error]HTTP 504: Unexpected HTTP response: 504",
            # Maven Central's rate limit, in cedar-cli's build-temp test.
            "[ERROR] The following artifacts could not be resolved: org.apache.maven.plugins:"
            "maven-resources-plugin:pom:3.4.0 (absent): Could not transfer artifact from/to central "
            "(https://repo.maven.apache.org/maven2): status code: 429, reason phrase: Too Many Requests",
            # A corrupt POM from Maven Central, in the train's messaging image.
            "#16 63.54 org.eclipse.aether.transfer.ChecksumFailureException: Checksum \n#16 63.54     at ",
            # GitHub's release host, in the Keycloak image.
            "#7 0.251 curl: (22) The requested URL returned error: 503",
        ):
            with self.subTest(text=text[:40]):
                self.assertIsNotNone(outside_fault(text))

    def test_a_status_code_wrapped_onto_the_next_line_is_still_found(self):
        self.assertIsNotNone(outside_fault("Could not transfer artifact x from/to central: status\ncode: 503"))

    def test_failures_of_the_code_are_not_outside_faults(self):
        for text in (
            "FAILED tests/test_release_modules.py::ReleaseModuleTest::test_reexports - AttributeError",
            "Error: expect(locator).toHaveValue(expected) failed",
            "Could not find artifact org.metadatacenter:cedar-parent:pom:9.9.9 in central",
            "curl: (22) The requested URL returned error: 404",
            "npm error code E404",
            "",
        ):
            with self.subTest(text=text[:40]):
                self.assertIsNone(outside_fault(text))

    def test_nexus_budget_answers_are_never_outside_faults(self):
        self.assertIsNone(outside_fault(
            "Could not transfer artifact from/to bmir-nexus (https://nexus.bmir.stanford.edu/repository/"
            "cedar-snapshots): status code: 429"))
        self.assertIsNotNone(outside_fault(
            "Could not transfer artifact from/to bmir-nexus (https://nexus.bmir.stanford.edu/repository/"
            "cedar-snapshots): status code: 503"))

    def test_npm_s_code_for_a_spent_nexus_budget_is_not_an_outside_fault(self):
        refused = ("npm error code E429\nnpm error 429 Too Many Requests - GET "
                   "https://{}/repository/npm-cedar/cedar-design-tokens")
        self.assertIsNone(outside_fault(refused.format("nexus.bmir.stanford.edu")))
        self.assertIsNotNone(outside_fault(refused.format("registry.npmjs.org")))


if __name__ == "__main__":
    unittest.main()
