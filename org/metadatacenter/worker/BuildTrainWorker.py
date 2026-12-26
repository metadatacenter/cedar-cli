"""Compatibility worker API; implementations live in train_support."""
import subprocess
import time

from org.metadatacenter.train_support.policy import SourceCIVerdict

from org.metadatacenter.train_support.survey import BranchDivergence

from org.metadatacenter.train_support import dispatch as _dispatch_component
from org.metadatacenter.train_support import preflight as _preflight_component
from org.metadatacenter.train_support import reporting as _reporting_component
from org.metadatacenter.train_support import status as _status_component
from org.metadatacenter.train_support import survey as _survey_component
from org.metadatacenter.train_support import workflow as _workflow_component


class BuildTrainWorker:
    BranchDivergence = BranchDivergence

    @staticmethod
    def _open_work():
        return _survey_component._open_work()

    @staticmethod
    def _source_alignment():
        return _survey_component._source_alignment()

    @staticmethod
    def _newest_dispatched_train():
        return _workflow_component._newest_dispatched_train()

    @staticmethod
    def _workflow_run(version):
        return _workflow_component._workflow_run(version)

    @staticmethod
    def status(version=None, watch=False):
        return _status_component.status(version, watch)

    @staticmethod
    def _configuration_summary():
        return _preflight_component._configuration_summary()

    @staticmethod
    def _active_workflow_runs():
        return _workflow_component._active_workflow_runs()

    @staticmethod
    def _publication_targets_preflight():
        return _preflight_component._publication_targets_preflight()

    @staticmethod
    def _npm_configuration_preflight():
        return _preflight_component._npm_configuration_preflight()

    @staticmethod
    def source_ci_survey(source=None, reporter=None):
        return _survey_component.source_ci_survey(source, reporter)

    @staticmethod
    def _source_ci_preflight(source=None):
        return _preflight_component._source_ci_preflight(source)

    @staticmethod
    def report_source_ci(show_all=False, dispatch_stale_contracts=False):
        return _reporting_component.report_source_ci(show_all, dispatch_stale_contracts)

    @staticmethod
    def main_ahead_survey(repositories=None):
        return _survey_component.main_ahead_survey(repositories)

    @staticmethod
    def report_main_ahead(show_all=False):
        return _reporting_component.report_main_ahead(show_all)

    @staticmethod
    def _local_configuration_preflight():
        return _preflight_component._local_configuration_preflight()

    @staticmethod
    def _smoke_gate_preflight(source=None):
        return _preflight_component._smoke_gate_preflight(source)

    @staticmethod
    def _anonymous_source_readability_preflight(source=None):
        return _preflight_component._anonymous_source_readability_preflight(source)

    @staticmethod
    def _preflight(selected, resume, rehearsal=False, *, skip_local_smoke=False):
        return _preflight_component._preflight(selected, resume, rehearsal, skip_local_smoke=skip_local_smoke)

    @staticmethod
    def _preflight_failure(findings, remote_checked=True):
        return _preflight_component._preflight_failure(findings, remote_checked)

    @staticmethod
    def dispatch(resume=None, dry_run=False, **release_intent):
        return _dispatch_component.dispatch(resume, dry_run, **release_intent)
