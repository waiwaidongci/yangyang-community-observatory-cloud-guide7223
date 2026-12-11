"""Wire each guide's actions through the same transactional operator interface."""
from . import audiences, decisions, desk, index, releases, underwriting


def configure(db):
    releases.configure(db)
    audiences.configure(db)
    index.configure(db)
    desk.configure(db)
    underwriting.configure(db)


def stage(db, data):
    return releases.stage(db, data, decisions.validate, index.write)


ACTIONS = {
    "open-evidence-shelf": releases.create,
    "advance-evidence-clock": releases.advance,
    "edition-change-summary": releases.edition_changes,
    "stage-observatory-weather-bundle": stage,
    "publish-observatory-weather-bundle": releases.publish,
    "register-audience": audiences.grant,
    "revoke-audience": audiences.revoke,
    "show-audience": audiences.inspect,
    "check-audience-export": audiences.check_export,
    "review-audience-transfer": audiences.review_transfer,
    "reader-epoch-history": audiences.replay_summary,
    "compare-audience-epoch": audiences.profile_change,
    "find-observatory-deck-guide": index.answer,
    "verify-reference": index.verify,
    "recheck-proof-set": index.compare_proof_set,
    "diagnose-observatory-checkpoints": index.reconcile,
    "compare-evidence-questions": index.compare,
    "explain-retrieved-excerpts": index.explain,
    "open-observatory-guidance-question": desk.open_file,
    "refine-evidence-question": desk.follow,
    "read-current-evidence": desk.reread,
    "list-evidence-turns": desk.recent_turns,
    "record-evidence-diagnostic": desk.record_diagnostic,
    "diagnostic-run-history": desk.diagnostic_timeline,
    "prepare-evidence-copy": desk.prepare,
    "issue-evidence-copy": desk.issue,
    "withdraw-evidence-copy": desk.withdraw,
    "register-weather-term": underwriting.register_term,
    "register-underwriting-policy": underwriting.register_policy,
    "open-underwriting-desk": underwriting.open_desk,
    "show-underwriting-desk": underwriting.show_desk,
    "price-weather-cover": underwriting.price_cover,
    "sign-underwriting-order": underwriting.sign_order,
    "receive-pairing-stub": underwriting.receive_stub,
    "read-underwriting-order": underwriting.read_order,
}

REPLAY_ACTIONS = {
    "sign-underwriting-order",
    "register-weather-term",
    "register-underwriting-policy",
    "open-underwriting-desk",
}
