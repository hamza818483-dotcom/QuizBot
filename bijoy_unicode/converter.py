import re
from bijoy_unicode.maps import *
from bijoy_unicode.utils.rearrange import rearrange_bijoy_text

# Fix চন্দ্রবিন্দু (ঁ) ordering: Bijoy/SutonnyMJ types ঁ BEFORE a following
# আ-কার/other post-kar (e.g. "nuv" -> "হঁা"), but correct Unicode Bangla
# always puts the কার right after the base consonant with ঁ after that
# (e.g. "হাঁ", not "হঁা"). This is intentionally a narrow, standalone regex
# -- NOT the existing (buggy/unused) rearrange_unicode_text() helper, which
# re-runs pre-kar repositioning on text that's already in correct Unicode
# order and corrupts it (e.g. turns "কোন" into "কােন"). Swapping just a
# bare "ঁ" + immediately-following post-kar pair has no such side effect.
_CHANDRABINDU_KAR_SWAP = re.compile('ঁ([ািীুূৃেৈোৌৗ])')

def _fix_chandrabindu_order(text: str) -> str:
    return _CHANDRABINDU_KAR_SWAP.sub(r'\1ঁ', text)

# "¯" ("half-স", i.e. স with its OWN built-in হসন্ত, used to start a
# স-initial conjunct like স্ত/স্থ -- see its entry in maps/__init__.py)
# already supplies the হসন্ত needed before a following fola (্র/্য/্ব).
# When a fola immediately follows, that fola's own leading হসন্ত is
# redundant and must be dropped, or the two combine into a double-হসন্ত
# (e.g. ¯ + ª(্র) -> "স্" + "্র" = "স্্র" instead of the correct "স্র",
# as in স্রোত). This is safe to fix generically after conversion: a
# genuine double-হসন্ত never occurs validly in Bangla.
_DOUBLE_HASANTA = re.compile('্্')

def _fix_double_hasanta(text: str) -> str:
    return _DOUBLE_HASANTA.sub('্', text)

def convert_bijoy_to_unicode(text: str) -> str:
    """Converts Bijoy text to Unicode.

    Args:
        text (str): Bijoy text to be converted.

    Returns:
        str: Converted Unicode text.
    """
    # Handle punctuations
    # Includes '।' (Bengali daari) and '॥' -- without a tab boundary here,
    # a trailing daari with no following space gets pulled into the
    # preceding e-kar/pre-kar segment by rearrange_bijoy_text's lookahead
    # and reordered along with it (e.g. "e‡m।" -> "বস।ে" instead of "বসে।").
    text = re.sub('([.,!?();:।॥-])', r'\t\1', text)
    text = re.sub('[\r\t\f\v  ]{2,}', ' ', text)
    
    # Handle new lines
    text = text.replace('\n', '\t\n')
    
    # Handle multiple char tokens
    for pre_pattern, post_pattern in bijoy_pre_map.items():
        text = text.replace(pre_pattern, post_pattern)
    
    # Segmentation    
    for bijoy_char, _ in bijoy_to_unicode.items():
        text = text.replace(bijoy_char, f'\t{bijoy_char}')
    
    rearranged_bijoy_text = rearrange_bijoy_text(text.strip())
    
    # Convert to Unicode
    for bijoy_char, uni_char in bijoy_to_unicode.items():
        rearranged_bijoy_text = rearranged_bijoy_text.replace(bijoy_char, uni_char)

    rearranged_bijoy_text = _fix_chandrabindu_order(rearranged_bijoy_text)
    rearranged_bijoy_text = _fix_double_hasanta(rearranged_bijoy_text)

    return rearranged_bijoy_text.strip()