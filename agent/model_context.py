"""Published API context limits for the model families GPT Local uses."""

import re

from config import DEFAULT_OUTPUT_LIMIT


# OpenAI model pages publish combined context and, for current flagships,
# an independent input limit. Unknown OpenAI IDs use a conservative fallback.
# https://developers.openai.com/api/docs/models
OPENAI_LONG_PRICED = {
    'gpt-6-astra', 'gpt-6-sol', 'gpt-6-luna', 'gpt-6.1-sol', 'gpt-6.1-terra',
    'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6.3-astra', 'gpt-5.5',
}
OPENAI_SEPARATE_INPUT = {'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6.3-astra'}
OPENAI_400K = {'gpt-5', 'gpt-5.1', 'gpt-5.2'}
OPENAI_200K = {'o3', 'o3-mini', 'o4-mini'}
# https://platform.claude.com/docs/en/build-with-claude/context-windows
CLAUDE_LONG = {
    'claude-fable-5', 'claude-fable-5-1', 'claude-fable-5-2',
    'claude-mythos-5', 'claude-mythos-5-1', 'claude-mythos-5-2', 'claude-mythos-preview',
    'claude-opus-4-6', 'claude-opus-4-7', 'claude-opus-4-8', 'claude-opus-5', 'claude-opus-5-5',
    'claude-sonnet-4-6', 'claude-sonnet-5', 'claude-sonnet-5-5', 'claude-haiku-5-5',
}


# The OpenAI IDs above each document a higher rate past 272k input tokens.
# https://developers.openai.com/api/docs/models
# https://platform.claude.com/docs/en/about-claude/pricing#long-context-pricing
PRICING_THRESHOLDS = dict.fromkeys(OPENAI_LONG_PRICED, 272_000) | {'claude-haiku-5-5': 100_000}
PRICING_MARGIN = 16_000


def model_base(model):
    base = re.sub(r'-(?:\d{4}-\d{2}-\d{2}|\d{8}|latest)$', '', model.lower())
    return base.replace('.', '-') if base.startswith('claude-') else base


def model_window(model):
    """Return (total context, maximum output, independent input ceiling)."""
    if isinstance(model, str) and model.lower().startswith('local/'):
        return 32_768, 8_192, None
    base = model_base(model)
    if base.startswith('claude-'):
        if base in CLAUDE_LONG:
            return 1_000_000, 128_000, None
        # The Claude API documents 200k for the other Claude models.
        return 200_000, 64_000, None
    if base in OPENAI_LONG_PRICED:
        return 1_050_000, 128_000, 922_000 if base in OPENAI_SEPARATE_INPUT else None
    if base in OPENAI_400K:
        return 400_000, 128_000, None
    if base in OPENAI_200K:
        return 200_000, 100_000, None
    return 64_000, 32_000, None


def context_input_limit(config):
    """Keep reply space and leave room below any long-context price threshold."""
    model = config.get('model', '')
    if isinstance(model, str) and model.lower().startswith('local/'):
        window = int(config.get('local_context_window') or 32_768)
        output = min(int(config.get('max_output_tokens', DEFAULT_OUTPUT_LIMIT)), max(1024, window // 3))
        reserve = max(2_048, min(8_192, window // 8), output)
        return max(1_024, window - reserve)
    window, max_output, max_input = model_window(model)
    output = min(config.get('max_output_tokens', DEFAULT_OUTPUT_LIMIT), max_output)
    window_limit = min(window - max(16_000, output), (max_input or window) - 8_000)
    threshold = PRICING_THRESHOLDS.get(model_base(model))
    return min(window_limit, threshold - PRICING_MARGIN) if threshold else window_limit
