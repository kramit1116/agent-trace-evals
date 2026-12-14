"""The attribute names we map must exist in the installed OpenTelemetry semantic-conventions package."""

import opentelemetry.semconv._incubating.attributes.gen_ai_attributes as gen_ai

from ate.semconv import GENAI_COLUMNS

KNOWN = {v for k, v in vars(gen_ai).items() if k.startswith("GEN_AI_") and isinstance(v, str)}


def test_every_mapped_name_is_a_real_genai_attribute():
    missing = [n for names in GENAI_COLUMNS.values() for n in names if n not in KNOWN]
    assert missing == []
