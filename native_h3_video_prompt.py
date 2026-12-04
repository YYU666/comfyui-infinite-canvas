"""The versioned plain-text contract of the independent H3 video adapter."""
import re


LEGACY = "h3-native-v1"
COMPAT = "h3-video-v2"
# Rows in the released H3 embedding matrix. Do not allocate new vocabulary IDs.
SPECIAL_IDS = {
    "<d>": 151669, "</d>": 151670, "<|cutoff|>": 151671,
    "<|lyrics_start|>": 151672, "<|lyrics_end|>": 151673,
    "<|caption_start|>": 151674, "<|caption_end|>": 151675,
}
MARKERS = re.compile("(" + "|".join(map(re.escape, SPECIAL_IDS)) + ")")


class H3VideoTokenizer:
    def __init__(self, base):
        self.base = base

    def __call__(self, text):
        # H3 disables prompt weighting. Only escaped literal parentheses are unescaped.
        text = text.replace(r"\(", "(").replace(r"\)", ")")
        ids = []
        for segment in MARKERS.split(text):
            if segment in SPECIAL_IDS:
                ids.append(SPECIAL_IDS[segment])
            elif segment:
                ids.extend(self.base(segment))
        return ids or [self.base.convert_tokens_to_ids("<|endoftext|>")]

    def convert_tokens_to_ids(self, token):
        if token in SPECIAL_IDS:
            return SPECIAL_IDS[token]
        return self.base.convert_tokens_to_ids(token)


def video_tokenizer(tokenizer, dialect):
    if dialect in (None, LEGACY):
        return tokenizer
    if dialect == COMPAT:
        return H3VideoTokenizer(tokenizer)
    raise ValueError("未知 H3 视频提示词版本。")
