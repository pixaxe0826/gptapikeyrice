"""Estimated USD cost calculation from provider-returned token usage."""
from agent.model_context import model_base
from provider import cache_counts

# Published / estimated USD rates per 1,000,000 tokens.
# Cache read/write are priced separately from uncached input tokens.
# Long-context multipliers apply when total input_tokens exceeds long_threshold.
MODEL_RATES = {
    # OpenAI flagship & reasoning families
    'gpt-6.3-astra': {'input': 10.0, 'cache_read': 1.0, 'output': 40.0, 'long_threshold': 272_000, 'long_in': 2.0, 'long_out': 1.5},
    'gpt-6.2-astra': {'input': 7.5, 'cache_read': 0.75, 'output': 30.0, 'long_threshold': 272_000, 'long_in': 2.0, 'long_out': 1.5},
    'gpt-6.2-sol': {'input': 5.0, 'cache_read': 0.5, 'output': 20.0, 'long_threshold': 272_000, 'long_in': 2.0, 'long_out': 1.5},
    'gpt-6.1-sol': {'input': 2.5, 'cache_read': 0.25, 'output': 15.0, 'long_threshold': 272_000, 'long_in': 2.0, 'long_out': 1.5},
    'gpt-6.1-terra': {'input': 1.25, 'cache_read': 0.125, 'output': 10.0, 'long_threshold': 272_000, 'long_in': 2.0, 'long_out': 1.5},
    'gpt-6-astra': {'input': 5.0, 'cache_read': 0.5, 'output': 20.0, 'long_threshold': 272_000, 'long_in': 2.0, 'long_out': 1.5},
    'gpt-6-sol': {'input': 2.5, 'cache_read': 0.25, 'output': 15.0, 'long_threshold': 272_000, 'long_in': 2.0, 'long_out': 1.5},
    'gpt-6-luna': {'input': 0.6, 'cache_read': 0.06, 'output': 3.0, 'long_threshold': 272_000, 'long_in': 2.0, 'long_out': 1.5},
    'gpt-5.5': {'input': 2.5, 'cache_read': 0.25, 'output': 15.0, 'long_threshold': 272_000, 'long_in': 2.0, 'long_out': 1.5},
    'gpt-5.2': {'input': 1.75, 'cache_read': 0.175, 'output': 14.0},
    'gpt-5.1': {'input': 1.25, 'cache_read': 0.125, 'output': 10.0},
    'gpt-5': {'input': 1.25, 'cache_read': 0.125, 'output': 10.0},
    'o3': {'input': 2.0, 'cache_read': 0.5, 'output': 8.0},
    'o3-mini': {'input': 1.1, 'cache_read': 0.275, 'output': 4.4},
    'o4-mini': {'input': 1.1, 'cache_read': 0.275, 'output': 4.4},
    'gpt-4o': {'input': 2.5, 'cache_read': 1.25, 'output': 10.0},
    'gpt-4o-mini': {'input': 0.15, 'cache_read': 0.075, 'output': 0.6},

    # Anthropic Claude families
    'claude-mythos-5-2': {'input': 15.0, 'cache_read': 1.5, 'cache_write': 18.75, 'output': 75.0},
    'claude-mythos-5-1': {'input': 15.0, 'cache_read': 1.5, 'cache_write': 18.75, 'output': 75.0},
    'claude-mythos-5': {'input': 15.0, 'cache_read': 1.5, 'cache_write': 18.75, 'output': 75.0},
    'claude-mythos-preview': {'input': 15.0, 'cache_read': 1.5, 'cache_write': 18.75, 'output': 75.0},
    'claude-fable-5-2': {'input': 15.0, 'cache_read': 1.5, 'cache_write': 18.75, 'output': 75.0},
    'claude-fable-5-1': {'input': 15.0, 'cache_read': 1.5, 'cache_write': 18.75, 'output': 75.0},
    'claude-fable-5': {'input': 15.0, 'cache_read': 1.5, 'cache_write': 18.75, 'output': 75.0},
    'claude-opus-5-6': {'input': 5.0, 'cache_read': 0.5, 'cache_write': 6.25, 'output': 25.0},
    'claude-opus-5-5': {'input': 5.0, 'cache_read': 0.5, 'cache_write': 6.25, 'output': 25.0},
    'claude-opus-5': {'input': 5.0, 'cache_read': 0.5, 'cache_write': 6.25, 'output': 25.0},
    'claude-opus-4-8': {'input': 5.0, 'cache_read': 0.5, 'cache_write': 6.25, 'output': 25.0},
    'claude-opus-4-7': {'input': 5.0, 'cache_read': 0.5, 'cache_write': 6.25, 'output': 25.0},
    'claude-opus-4-6': {'input': 5.0, 'cache_read': 0.5, 'cache_write': 6.25, 'output': 25.0},
    'claude-opus-4-5': {'input': 5.0, 'cache_read': 0.5, 'cache_write': 6.25, 'output': 25.0},
    'claude-sonnet-5-5': {'input': 3.0, 'cache_read': 0.3, 'cache_write': 3.75, 'output': 15.0},
    'claude-sonnet-5': {'input': 3.0, 'cache_read': 0.3, 'cache_write': 3.75, 'output': 15.0},
    'claude-sonnet-4-6': {'input': 3.0, 'cache_read': 0.3, 'cache_write': 3.75, 'output': 15.0},
    'claude-sonnet-4-5': {'input': 3.0, 'cache_read': 0.3, 'cache_write': 3.75, 'output': 15.0},
    'claude-haiku-5-5': {'input': 1.0, 'cache_read': 0.1, 'cache_write': 1.25, 'output': 5.0, 'long_threshold': 100_000, 'long_in': 2.0, 'long_out': 1.5},
    'claude-haiku-4-5': {'input': 1.0, 'cache_read': 0.1, 'cache_write': 1.25, 'output': 5.0},
}


def rates_for(model):
    if not isinstance(model, str) or not model.strip():
        return None
    base = model_base(model)
    if base in MODEL_RATES:
        return MODEL_RATES[base]
    # Family prefix fallback for newer point releases within known families
    for prefix, fallback in (
        ('claude-mythos', MODEL_RATES['claude-mythos-5-2']),
        ('claude-fable', MODEL_RATES['claude-fable-5-2']),
        ('claude-opus', MODEL_RATES['claude-opus-5-5']),
        ('claude-sonnet', MODEL_RATES['claude-sonnet-5-5']),
        ('claude-haiku', MODEL_RATES['claude-haiku-5-5']),
        ('gpt-6.3-astra', MODEL_RATES['gpt-6.3-astra']),
        ('gpt-6.2-astra', MODEL_RATES['gpt-6.2-astra']),
        ('gpt-6.2-sol', MODEL_RATES['gpt-6.2-sol']),
        ('gpt-6.1-sol', MODEL_RATES['gpt-6.1-sol']),
        ('gpt-6.1-terra', MODEL_RATES['gpt-6.1-terra']),
        ('gpt-6-astra', MODEL_RATES['gpt-6-astra']),
        ('gpt-6-sol', MODEL_RATES['gpt-6-sol']),
        ('gpt-6-luna', MODEL_RATES['gpt-6-luna']),
    ):
        if base.startswith(prefix):
            return fallback
    return None


def estimate_cost(model, usage):
    """Return estimated USD cost for a single usage dict, or None if unpriced."""
    if not isinstance(usage, dict):
        return None
    if isinstance(model, str) and model.lower().startswith('local/'):
        return 0.0
    rates = rates_for(model)
    if not rates:
        return None
    input_tokens = usage.get('input_tokens')
    output_tokens = usage.get('output_tokens')
    if type(input_tokens) is not int or input_tokens < 0:
        return None
    if type(output_tokens) is not int or output_tokens < 0:
        output_tokens = 0
    reads, writes = cache_counts(usage)
    cached_read = reads or 0
    cached_write = writes or 0
    uncached_input = max(0, input_tokens - cached_read - cached_write)

    in_mult = 1.0
    out_mult = 1.0
    threshold = rates.get('long_threshold')
    if threshold and input_tokens > threshold:
        in_mult = rates.get('long_in', 1.0)
        out_mult = rates.get('long_out', 1.0)

    input_rate = rates['input'] * in_mult
    read_rate = rates.get('cache_read', rates['input'] * 0.1) * in_mult
    write_rate = rates.get('cache_write', rates['input'] * 1.25) * in_mult
    output_rate = rates['output'] * out_mult

    usd = (
        uncached_input * input_rate
        + cached_read * read_rate
        + cached_write * write_rate
        + output_tokens * output_rate
    ) / 1_000_000.0
    return round(usd, 6)
