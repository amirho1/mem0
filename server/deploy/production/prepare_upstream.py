"""Apply the environment settings missing from the upstream server release."""

from pathlib import Path

main = Path('/app/main.py')
source = main.read_text()
anchors = {
    'set_session_factory(SessionLocal)': '''logging.getLogger("mem0.memory.main").setLevel(logging.WARNING)
if os.environ.get("MEM0_LOCAL_EXTRACTION", "true").lower() == "true":
    from local_extraction import install
    install()

set_session_factory(SessionLocal)''',
    '"temperature": 0.2, "model": DEFAULT_LLM_MODEL': '''"temperature": 0.2, "model": DEFAULT_LLM_MODEL,
            "max_tokens": int(os.environ.get("MEM0_LLM_MAX_TOKENS", "256"))''',
    '"collection_name": POSTGRES_COLLECTION_NAME,': '''"collection_name": POSTGRES_COLLECTION_NAME,
            "embedding_model_dims": int(os.environ["MEM0_EMBEDDING_DIMS"]),''',
    '"embedder": {"provider": "openai", "config": {"api_key": OPENAI_API_KEY, "model": DEFAULT_EMBEDDER_MODEL}},': '''"embedder": {
        "provider": "openai",
        "config": {
            "api_key": os.environ["MEM0_EMBEDDING_API_KEY"],
            "model": DEFAULT_EMBEDDER_MODEL,
            "openai_base_url": os.environ["MEM0_EMBEDDING_BASE_URL"],
        },
    },''',
}
for old, new in anchors.items():
    if source.count(old) != 1:
        raise SystemExit(f'Expected exactly one upstream anchor: {old}')
    source = source.replace(old, new, 1)
main.write_text(source)
