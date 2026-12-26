"""The artifact document store's unique @id indexes, as the check reports them."""
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from org.metadatacenter.util.ProcessRunner import CommandOutput
from org.metadatacenter.worker.StoreWorker import StoreWorker

ENVIRONMENT = {
    "CEDAR_MONGO_HOST": "127.0.0.1",
    "CEDAR_MONGO_PORT": "27017",
    "CEDAR_MONGO_APP_USER_NAME": "cedarMongoUser",
    "CEDAR_MONGO_APP_USER_PASSWORD": "secret",
}

PROVISIONED = CommandOutput([
    "templates\t4899\tunique",
    "template-elements\t5612\tunique",
    "template-fields\t141773\tunique",
    "template-instances\t150583\tunique",
    "value-constraints\t17\tunique",
], 0)

UNPROVISIONED = CommandOutput([
    "templates\t4899\tmissing",
    "template-elements\t5612\tmissing",
    "template-fields\t141773\tmissing",
    "template-instances\t150583\tunique",
    "value-constraints\t17\tunique",
], 0)


class StoreCheckTest(unittest.TestCase):
    def _check(self, output, environment=None):
        with patch.object(StoreWorker, "_shell", return_value="mongosh"), \
                patch("org.metadatacenter.worker.StoreWorker.ModeManager.profile_environment",
                      return_value=environment if environment is not None else ENVIRONMENT):
            return StoreWorker.check_stores(runner=lambda: output)

    def test_a_provisioned_store_passes(self):
        self.assertEqual(0, self._check(PROVISIONED))

    def test_definitions_need_a_count_and_a_unique_index_even_when_empty(self):
        legacy = PROVISIONED[:-1]
        self.assertEqual(1, self._check(CommandOutput(legacy, 0)))
        for count, state, code in (("0", "unique", 0), ("?", "unique", 1), ("17", "missing", 1)):
            row = f"value-constraints\t{count}\t{state}"
            self.assertEqual(code, self._check(CommandOutput(legacy + [row], 0)))

    def test_definition_count_is_reported_separately(self):
        with patch("org.metadatacenter.worker.StoreWorker.Table") as table, \
                patch("org.metadatacenter.worker.StoreWorker.console"):
            self.assertEqual(0, self._check(PROVISIONED))
            table.return_value.add_row.assert_any_call("value-constraints", "17", "yes")

    def test_a_missing_index_fails(self):
        self.assertEqual(1, self._check(UNPROVISIONED))

    def test_absent_collection_is_distinct_from_an_empty_collection_or_unreachable_store(self):
        rows = CommandOutput(PROVISIONED[:-1] + ["value-constraints\t-\tabsent"], 0)
        with patch("org.metadatacenter.worker.StoreWorker.Table") as table, \
                patch("org.metadatacenter.worker.StoreWorker.console") as console:
            self.assertEqual(1, self._check(rows))
            table.return_value.add_row.assert_any_call("templates", "4899", "yes")
            table.return_value.add_row.assert_any_call("value-constraints", "-", "[red]NO[/red]")
            printed = str(console.print.call_args_list)
            self.assertIn("value-constraints collection does not exist", printed)
            self.assertNotIn("store did not answer", printed)

    def test_a_collection_the_store_did_not_report_fails(self):
        partial = CommandOutput(["templates\t4899\tunique"], 0)
        self.assertEqual(1, self._check(partial))

    def test_a_store_that_does_not_answer_fails(self):
        """An unreadable store is unknown, which the check must not read as provisioned."""
        self.assertEqual(1, self._check(CommandOutput([], 1)))

    def test_absent_credentials_fail_before_connecting(self):
        self.assertEqual(1, self._check(PROVISIONED, environment={"CEDAR_MONGO_HOST": "127.0.0.1"}))

    def test_no_mongo_shell_fails(self):
        with patch.object(StoreWorker, "_shell", return_value=None):
            self.assertEqual(1, StoreWorker.check_stores(runner=lambda: PROVISIONED))

    def test_the_password_travels_in_the_environment_and_never_on_the_command_line(self):
        password = "p@ss:w/rd%'$(x)"
        environment = {**ENVIRONMENT, "CEDAR_MONGO_APP_USER_PASSWORD": password}
        with patch.object(StoreWorker, "_shell", return_value="/usr/bin/mongosh"), \
                patch("org.metadatacenter.worker.StoreWorker.ModeManager.profile_environment",
                      return_value=environment), \
                patch("org.metadatacenter.worker.StoreWorker.run_process", return_value=PROVISIONED) as run:
            self.assertEqual(0, StoreWorker.check_stores())
        command = run.call_args.args[0]
        uri = run.call_args.kwargs["env"]["CEDAR_STORE_CHECK_URI"]
        self.assertEqual(["/usr/bin/mongosh", "--nodb", "--quiet", "--eval"], command[:4])
        for argument in command:
            self.assertNotIn(password, argument)
            self.assertNotIn("mongodb://", argument)
        self.assertEqual("mongodb://cedarMongoUser:p%40ss%3Aw%2Frd%25%27%24%28x%29@127.0.0.1:27017/cedar", uri)
        self.assertEqual(password, unquote(urlsplit(uri).password))

    def test_the_probe_never_carries_the_password_into_its_output(self):
        """The shell is handed the URI; nothing the check prints may hold it."""
        with patch.object(StoreWorker, "_shell", return_value="mongosh"), \
                patch("org.metadatacenter.worker.StoreWorker.ModeManager.profile_environment",
                      return_value=ENVIRONMENT), \
                patch("org.metadatacenter.worker.StoreWorker.console") as console:
            StoreWorker.check_stores(runner=lambda: PROVISIONED)
        printed = " ".join(str(call) for call in console.print.call_args_list)
        self.assertNotIn(ENVIRONMENT["CEDAR_MONGO_APP_USER_PASSWORD"], printed)


if __name__ == "__main__":
    unittest.main()
