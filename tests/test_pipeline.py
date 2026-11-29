import unittest
from datetime import datetime, timezone

from core import instagram_handle_from_profile_url, verified_profile_reason
from daily_counter import apply_properties
from qualification import new_receipt, receipt_properties
from pipeline import (
    NEEDS_RESEARCH,
    READY_TO_SEND,
    REJECTED,
    _duplicate_owners,
    _entry_complete,
    _is_empty_row,
    _ready_row_needs_repair,
    _today_utc_bounds,
    stage_from_ai,
)


class PipelineStageTests(unittest.TestCase):
    def test_ready_to_send_when_qualified_with_evidence(self):
        self.assertEqual(
            stage_from_ai({"eligible": True, "evidence_sufficient": True}),
            READY_TO_SEND,
        )

    def test_needs_research_when_evidence_is_missing(self):
        self.assertEqual(
            stage_from_ai({"eligible": True, "evidence_sufficient": False}),
            NEEDS_RESEARCH,
        )

    def test_rejected_when_not_eligible(self):
        self.assertEqual(
            stage_from_ai({"eligible": False, "evidence_sufficient": True}),
            REJECTED,
        )

    def test_completely_empty_row_is_skipped(self):
        self.assertTrue(
            _is_empty_row(
                {
                    "candidate": "",
                    "instagram_handle": "",
                    "personalised_dm_angle": "",
                }
            )
        )

    def test_named_prospect_is_not_empty(self):
        self.assertFalse(
            _is_empty_row(
                {
                    "candidate": "Fighter",
                    "instagram_handle": "",
                    "personalised_dm_angle": "",
                }
            )
        )

    def test_entry_runs_profile_gate_when_candidate_and_evidence_exist(self):
        self.assertTrue(
            _entry_complete(
                {
                    "candidate": "Yash Patel",
                    "verified_profile_url": "",
                    "instagram_handle": "",
                    "personalised_dm_angle": "Won his second European title.",
                }
            )
        )

    def test_partial_entry_does_not_run_ai(self):
        self.assertFalse(
            _entry_complete(
                {
                    "candidate": "Yash Patel",
                    "verified_profile_url": "https://www.instagram.com/yashboxing/",
                    "instagram_handle": "",
                    "personalised_dm_angle": "",
                }
            )
        )

    def test_broken_ready_row_is_reprocessed(self):
        page = {
            "properties": {
                "Priority Score": {"number": 0},
                "AI Qualification Reason": {"rich_text": []},
                "Draft DM": {"rich_text": []},
                "Instagram Handle": {"rich_text": []},
                "Outreach Approach": {"select": None},
            }
        }
        self.assertTrue(_ready_row_needs_repair(page))

    def test_stale_ready_fight_is_reprocessed(self):
        page = {
            "id": "test-id",
            "properties": {
                "Candidate": {"type": "title", "title": [{"plain_text": "Dean"}]},
                "Personalised DM Angle": {"type": "rich_text", "rich_text": [{"plain_text": "upcoming fight 26 September 2026"}]},
                "Priority Score": {"number": 80},
                "AI Qualification Reason": {"rich_text": [{"plain_text": "Upcoming bout"}]},
                "Draft DM": {"type": "rich_text", "rich_text": [{"plain_text": "M1: you've got a fight coming up"}]},
                "Instagram Handle": {"rich_text": [{"plain_text": "dean"}]},
                "Outreach Approach": {"type": "select", "select": {"name": "B"}},
            },
        }
        self.assertTrue(_ready_row_needs_repair(page))

    def test_complete_ready_row_is_not_reprocessed(self):
        def text(value):
            return {"type": "rich_text", "rich_text": [{"plain_text": value}]}
        page = {"id": "approved", "properties": {
            "Candidate": {"type": "title", "title": [{"plain_text": "Fighter"}]},
            "Verified Profile URL": {"type": "url", "url": "https://instagram.com/fighter/"},
            "Personalised DM Angle": text("Recent boxing training"),
            "Sport": {"type": "select", "select": {"name": "Boxing"}},
            "Priority Score": {"number": 70},
            "AI Qualification Reason": text("Qualified"),
            "Draft DM": text("Yo..."), "Instagram Handle": text("fighter"),
            "Outreach Approach": {"type": "select", "select": {"name": "A"}},
        }}
        page = apply_properties(page, receipt_properties(new_receipt(page, "2026-10-08T12:00:00Z")))
        self.assertFalse(_ready_row_needs_repair(page))

    def test_daily_counter_uses_london_calendar_day(self):
        start, end = _today_utc_bounds(
            datetime(2026, 10, 8, 12, 0, tzinfo=timezone.utc)
        )
        self.assertEqual(start.isoformat(), "2026-10-07T23:00:00+00:00")
        self.assertEqual(end.isoformat(), "2026-10-08T23:00:00+00:00")





class DuplicateProfileTests(unittest.TestCase):
    @staticmethod
    def prospect(id, url, stage="", **flags):
        return {
            "id": id, "url": f"https://www.notion.so/{id}", **flags,
            "properties": {
                "Verified Profile URL": {"type": "url", "url": url},
                "Stage": {"id": "stage-id", "type": "select",
                          "select": {"name": stage} if stage else None},
            },
        }

    def test_existing_contacted_beats_new_ready_despite_url_variants(self):
        old = self.prospect("old", "https://www.instagram.com/Fighter/?igsh=abc#x", "Contacted")
        new = self.prospect("new", "https://instagram.com/fighter/", "Ready to Send")
        self.assertIs(_duplicate_owners([old, new], "stage-id")["fighter"], old)

    def test_oldest_wins_same_stage(self):
        old = self.prospect("old", "https://instagram.com/fighter", "Ready to Send")
        new = self.prospect("new", "https://www.instagram.com/FIGHTER/", "Ready to Send")
        self.assertIs(_duplicate_owners([old, new], "stage-id")["fighter"], old)

    def test_existing_terminal_status_blocks_fresh_blank_record(self):
        old = self.prospect("old", "https://instagram.com/fighter", "Screened Out")
        new = self.prospect("new", "https://instagram.com/fighter/", "")
        self.assertIs(_duplicate_owners([old, new], "stage-id")["fighter"], old)

    def test_ai_queue_beats_blank_stage(self):
        blank = self.prospect("blank", "https://instagram.com/fighter/")
        queued = self.prospect("queued", "https://instagram.com/fighter", "AI Queue")
        self.assertIs(_duplicate_owners([blank, queued], "stage-id")["fighter"], queued)

    def test_duplicate_hold_never_outranks_retained_ready(self):
        ready = self.prospect("ready", "https://instagram.com/fighter/", "Ready to Send")
        held = self.prospect("held", "https://instagram.com/fighter/", "Review Hold")
        held["properties"]["AI Qualification Reason"] = {
            "type": "rich_text", "rich_text": [{"plain_text": "Duplicate @fighter: existing ready"}],
        }
        self.assertIs(_duplicate_owners([ready, held], "stage-id")["fighter"], ready)

    def test_duplicate_stage_cannot_become_owner(self):
        duplicate = self.prospect("duplicate", "https://instagram.com/fighter/", "Duplicate")
        blank = self.prospect("blank", "https://instagram.com/fighter", "")
        self.assertEqual(_duplicate_owners([duplicate], "stage-id"), {})
        self.assertIs(_duplicate_owners([duplicate, blank], "stage-id")["fighter"], blank)

    def test_manual_review_hold_still_blocks_ready(self):
        held = self.prospect("held", "https://instagram.com/fighter/", "Review Hold")
        ready = self.prospect("ready", "https://instagram.com/fighter/", "Ready to Send")
        self.assertIs(_duplicate_owners([held, ready], "stage-id")["fighter"], held)

    def test_archived_and_invalid_profiles_are_ignored(self):
        archived = self.prospect("old", "https://instagram.com/fighter/", "Accepted", archived=True)
        current = self.prospect("new", "https://instagram.com/fighter/", "")
        invalid = self.prospect("post", "https://instagram.com/p/abc/", "Accepted")
        self.assertEqual(_duplicate_owners([archived, current, invalid], "stage-id"), {"fighter": current})


class InstagramVerificationTests(unittest.TestCase):
    def test_extracts_handle_from_copied_profile_url(self):
        self.assertEqual(
            instagram_handle_from_profile_url(
                "https://www.instagram.com/poonia_boxer_/?igsh=abc123"
            ),
            "poonia_boxer_",
        )

    def test_rejects_invalid_dot_handles(self):
        for handle in (".", ".fighter", "fighter.", "fight..er"):
            with self.subTest(handle=handle):
                self.assertIsNone(instagram_handle_from_profile_url(f"https://instagram.com/{handle}/"))

    def test_rejects_typed_handle_without_profile_url(self):
        self.assertIsNone(instagram_handle_from_profile_url("poonia_boxer_"))

    def test_rejects_instagram_post_url(self):
        self.assertIsNone(
            instagram_handle_from_profile_url(
                "https://www.instagram.com/p/ABC123/"
            )
        )

    def test_rejects_non_instagram_url(self):
        self.assertIsNone(
            instagram_handle_from_profile_url("https://example.com/poonia_boxer_/")
        )

    def test_missing_verified_url_requires_research(self):
        handle, reason = verified_profile_reason(
            {"verified_profile_url": "", "instagram_handle": "made_up_handle"}
        )
        self.assertIsNone(handle)
        self.assertIn("Verified Profile URL", reason)

    def test_verified_url_becomes_authoritative_handle(self):
        handle, reason = verified_profile_reason(
            {
                "verified_profile_url": "https://instagram.com/poonia_boxer_/",
                "instagram_handle": "deepak_poonia_boxer",
            }
        )
        self.assertEqual(handle, "poonia_boxer_")
        self.assertIsNone(reason)


if __name__ == "__main__":
    unittest.main()
