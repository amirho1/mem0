"""Bound the upstream extraction request for the local CPU model."""

import json
from functools import wraps
from unicodedata import normalize

from mem0.llms.openai import OpenAILLM
from mem0.memory import main as memory_module

MAX_NEW_MESSAGE_BYTES = 1600
SYSTEM_PROMPT = (
    'Save each durable fact explicitly stated by the user. Reply ONLY with JSON matching '
    '{"memory":[{"text":"fact"}]}. Example: My emergency contact is Jane. -> '
    '{"memory":[{"text":"The user\'s emergency contact is Jane."}]}'
)
EXTRACTION_FORMAT = {
    'type': 'json_schema',
    'json_schema': {
        'name': 'memories',
        'strict': True,
        'schema': {
            'type': 'object',
            'properties': {
                'memory': {
                    'type': 'array',
                    'items': {
                        'type': 'object',
                        'properties': {'text': {'type': 'string'}},
                        'required': ['text'],
                        'additionalProperties': False,
                    },
                },
            },
            'required': ['memory'],
            'additionalProperties': False,
        },
    },
}


def clip(text, budget):
    return str(text or '').encode('utf-8')[:budget].decode('utf-8', errors='ignore')


def normalized(text):
    return ' '.join(normalize('NFC', text).casefold().split())


def install():
    def bounded_prompt(*, new_messages, custom_instructions=None, **_context):
        content = clip(new_messages, MAX_NEW_MESSAGE_BYTES + 50)
        if custom_instructions:
            content += '\n\nExtraction preferences: ' + clip(custom_instructions, 150)
        return content

    original_generate = OpenAILLM.generate_response

    @wraps(original_generate)
    def generate(self, messages, response_format=None, *args, **kwargs):
        if not messages or messages[0].get('content') != SYSTEM_PROMPT:
            return original_generate(self, messages, response_format, *args, **kwargs)
        kwargs.update(temperature=0, top_p=1, seed=42)
        response = original_generate(self, messages, EXTRACTION_FORMAT, *args, **kwargs)
        source = normalized(messages[-1]['content'].split('\n\nExtraction preferences: ', 1)[0])
        try:
            parsed = json.loads(response)
            supported = []
            for memory in parsed['memory']:
                phrase = normalized(memory['text'])
                if phrase and phrase in source:
                    supported.append(memory)
        except (KeyError, TypeError, ValueError):
            return '{"memory":[]}'
        return json.dumps({'memory': supported}, ensure_ascii=False)

    memory_module.ADDITIVE_EXTRACTION_PROMPT = SYSTEM_PROMPT
    memory_module.generate_additive_extraction_prompt = bounded_prompt
    OpenAILLM.generate_response = generate
