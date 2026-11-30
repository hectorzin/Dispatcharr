from unittest.mock import patch

from django.test import SimpleTestCase

from apps.channels.epg_matching import try_epg_name_match


class EPGMatchProfileExecutionTests(SimpleTestCase):
    thresholds = {
        "FUZZY_HIGH_CONFIDENCE": 98,
        "FUZZY_SKIP_ML": 98,
        "FUZZY_MEDIUM_CONFIDENCE": 95,
        "ML_HIGH_CONFIDENCE": 0.95,
        "ML_LAST_RESORT": 0.95,
        "FUZZY_LAST_RESORT_MIN": 95,
    }
    channel = {"id": 1, "name": "Example 2", "norm_chan": "example 2"}
    candidate = {
        "id": 2, "name": "Example 2 HD", "tvg_id": "example.2",
        "norm_name": "example 2 hd", "norm_names": ["example 2 hd"],
    }

    def test_fuzzy_can_be_disabled_without_disabling_ml(self):
        with patch("apps.channels.epg_matching.get_sentence_transformer", return_value=(object(), object())), \
             patch("apps.channels.epg_matching._ml_cosine_similarities", return_value=[0.99]):
            match = try_epg_name_match(
                self.channel, 96, self.candidate, [(96, self.candidate)],
                is_bulk_matching=False, use_ml=True, thresholds=self.thresholds,
                use_fuzzy=False,
            )
        self.assertIs(match, self.candidate)

    def test_ml_can_be_disabled_while_fuzzy_remains_enabled(self):
        match = try_epg_name_match(
            self.channel, 99, self.candidate, [(99, self.candidate)],
            is_bulk_matching=False, use_ml=False, thresholds=self.thresholds,
            use_fuzzy=True,
        )
        self.assertIs(match, self.candidate)

    def test_disabling_both_fuzzy_and_ml_leaves_a_fuzzy_candidate_unmatched(self):
        match = try_epg_name_match(
            self.channel, 100, self.candidate, [(100, self.candidate)],
            is_bulk_matching=False, use_ml=False, thresholds=self.thresholds,
            use_fuzzy=False,
        )
        self.assertIsNone(match)
