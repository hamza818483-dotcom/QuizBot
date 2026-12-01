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
    "^",  # ব-ফলা (e.g. শ^াস -> শ্বাস) -- generic fallback for any
          # consonant+ba-fola combo not already pre-composed as its own
          # fixed glyph in bijoy_pre_map (those still take priority since
          # bijoy_pre_map substitution runs first).
}