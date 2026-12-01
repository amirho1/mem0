"""Private OpenAI-compatible embeddings backed by multilingual E5."""

import os
import secrets
from typing import Annotated

import numpy as np
import onnxruntime as ort
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field, StringConstraints
from tokenizers import Tokenizer

MODEL = 'multilingual-e5-small'
API_KEY = os.environ['MEM0_EMBEDDING_API_KEY']
Text = Annotated[str, StringConstraints(min_length=1, max_length=65_536)]

options = ort.SessionOptions()
options.intra_op_num_threads = 2
options.inter_op_num_threads = 1
session = ort.InferenceSession('/model/model.onnx', options, providers=['CPUExecutionProvider'])
input_names = {item.name for item in session.get_inputs()}
tokenizer = Tokenizer.from_file('/model/tokenizer.json')
tokenizer.enable_truncation(max_length=512)
tokenizer.enable_padding(pad_id=1, pad_token='<pad>')

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


class EmbeddingRequest(BaseModel):
    input: Text | Annotated[list[Text], Field(min_length=1, max_length=100)]
    model: str
    encoding_format: str = 'float'


@app.get('/health')
def health():
    return {'status': 'ok'}


@app.post('/v1/embeddings')
def embed(body: EmbeddingRequest, authorization: str = Header(default='')):
    if not secrets.compare_digest(authorization.encode(), f'Bearer {API_KEY}'.encode()):
        raise HTTPException(401, 'Authentication required')
    if body.model != MODEL or body.encoding_format != 'float':
        raise HTTPException(400, 'Unsupported embedding model or encoding')
    texts = [body.input] if isinstance(body.input, str) else body.input
    objects = []
    count = 0
    for start in range(0, len(texts), 8):
        batch = tokenizer.encode_batch(['query: ' + text for text in texts[start:start + 8]])
        mask = np.array([tokens.attention_mask for tokens in batch], dtype=np.int64)
        inputs = {
            'input_ids': np.array([tokens.ids for tokens in batch], dtype=np.int64),
            'attention_mask': mask,
            'token_type_ids': np.array([tokens.type_ids for tokens in batch], dtype=np.int64),
        }
        hidden = session.run(None, {key: inputs[key] for key in input_names})[0]
        averaged = (hidden * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
        normalized = averaged / np.maximum(np.linalg.norm(averaged, axis=1, keepdims=True), 1e-12)
        objects.extend({'object': 'embedding', 'index': start + i, 'embedding': vector.tolist()}
                       for i, vector in enumerate(normalized))
        count += int(mask.sum())
    return {'object': 'list', 'data': objects, 'model': MODEL,
            'usage': {'prompt_tokens': count, 'total_tokens': count}}
