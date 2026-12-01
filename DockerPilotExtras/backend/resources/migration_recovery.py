"""Read-only access to persistent migration recovery journals."""
from backend.services.migration_recovery import RecoveryJournalError
from backend.services.migration_reconciliation import list_journals, read_journal, reconcile_journal


def create_recovery_resources(*, Resource, request, directory, load_servers_config,
                              execute_docker, execute_command, access_allowed):
    class MigrationRecoveryCollection(Resource):
        def get(self):
            if not access_allowed():
                return {"error": "Recovery diagnostics unavailable"}, 403
            try:
                return list_journals(directory, after=request.args.get("after", ""))
            except ValueError:
                return {"error": "Invalid recovery cursor"}, 400
            except (OSError, RecoveryJournalError):
                return {"error": "Recovery journal directory unavailable"}, 503

    class MigrationRecoveryDetail(Resource):
        def get(self, journal_id):
            if not access_allowed():
                return {"error": "Recovery diagnostics unavailable"}, 403
            try:
                journal = read_journal(directory, journal_id)
            except ValueError:
                return {"error": "Invalid or unreadable recovery journal"}, 400
            except FileNotFoundError:
                return {"error": "Recovery journal not found"}, 404
            except (OSError, RecoveryJournalError):
                return {"error": "Recovery journal unavailable"}, 503
            if request.args.get("reconcile") == "true":
                return reconcile_journal(journal, load_servers_config, execute_docker, execute_command)
            return journal

    return MigrationRecoveryCollection, MigrationRecoveryDetail
