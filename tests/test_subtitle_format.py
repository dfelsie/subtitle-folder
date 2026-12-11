import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runner'))
from subtitle_format import format_srt


class FormattingTests(unittest.TestCase):
    def test_overlapping_word_ends_do_not_overlap_captions_or_drop_words(self):
        words = [{'word': 'An opening sentence.', 'startTime': 0, 'endTime': 1.16},
                 {'word': 'Next sentence.', 'startTime': 1.08, 'endTime': 2.4}]
        text = format_srt(words)
        self.assertIn('00:00:00,000 --> 00:00:01,080', text)
        self.assertIn('00:00:01,080 --> 00:00:02,400', text)
        self.assertEqual(text.count('An opening sentence.'), 1)
        self.assertEqual(text.count('Next sentence.'), 1)

    def test_short_sentence_is_kept_with_following_phrase(self):
        text = format_srt([{'word': 'Okay.', 'startTime': 0, 'endTime': .16},
                           {'word': 'You can relax now.', 'startTime': .24, 'endTime': 2}])
        self.assertEqual(text.count(' --> '), 1)
        self.assertIn('Okay. You can relax now.', text)

    def test_isolated_short_word_gets_reading_time_in_pause(self):
        text = format_srt([{'word': 'Okay.', 'startTime': 0, 'endTime': .16},
                           {'word': 'Rest.', 'startTime': 4, 'endTime': 4.16}])
        self.assertIn('00:00:00,000 --> 00:00:01,000', text)
        self.assertIn('00:00:04,000 --> 00:00:05,000', text)

    def test_invalid_times_fail_instead_of_publishing_broken_subtitles(self):
        for start,end in [(1,0),(-1,0),(float('nan'),2),(1,float('inf'))]:
            with self.assertRaises(ValueError):
                format_srt([{'word':'Oops', 'startTime':start,'endTime':end}])

    def test_empty_transcript_does_not_create_an_empty_cue(self):
        self.assertEqual(format_srt([]), '')


if __name__ == '__main__': unittest.main()
