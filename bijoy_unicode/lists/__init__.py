bijoy_kars = [
    'v', # া
    'w', # ি
    'x', # ী
    'y', # ু
    'z', # ু 
    "~", #  ূ
    "„", #  ৃ
    "‡", #  ে 
    "†", #  ে
    "‰", #  ৈ 
    "ˆ", #  ৈ
    "Š" # ৗ
]

bijoy_pre_kars = ['w', "‡", "†", "‰", "ˆ"]
bijoy_post_kars = ['v', 'x', 'y', 'z', "~", "„", "Š"]

bijoy_fola = {
    "¨",  # য-ফলা
    "«",  # র-ফলা
    "ª",  # second, visually-similar but DIFFERENT র-ফলা glyph (U+00AA vs
          # «'s U+00AB) -- both decode to the same ্র in bijoy_to_unicode,
          # but only « was ever registered here, so any kar/fola-ordering
          # logic that looks ahead for a fola (e.g. the e-kar/o-kar branch
          # above) silently missed every র-ফলা typed with this glyph,
          # producing broken order like "†¯ªvZ" -> "স্ে্রাত" instead of
          # "স্রোত" (the া never got pulled past the র-ফলা to combine
          # with ে into ো around the whole স্র cluster).
    "^",  # ব-ফলা (e.g. শ^াস -> শ্বাস) -- generic fallback for any
          # consonant+ba-fola combo not already pre-composed as its own
          # fixed glyph in bijoy_pre_map (those still take priority since
          # bijoy_pre_map substitution runs first).
    "Ÿ",  # second ব-ফলা glyph slot (e.g. wRnŸv -> জিহ্বা) -- same
          # reordering need as ^ above.
}