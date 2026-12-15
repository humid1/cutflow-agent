"""Local planning API prototype. Do not expose it to untrusted networks."""
from pathlib import Path
import sys

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'packages' / 'planner'))
from planner import Sentence, select

app = FastAPI(title='CutFlow local planning prototype')


class TranscriptSentence(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    startMs: int = Field(ge=0)
    endMs: int = Field(gt=0)
    text: str = Field(min_length=1, max_length=5000)


class PlanRequest(BaseModel):
    topic: str = Field(min_length=1, max_length=200)
    targetSec: int = 45
    requiredKeyword: str = Field(default='', max_length=200)
    sentences: list[TranscriptSentence] = Field(max_length=2000)


@app.get('/health')
def health():
    return {'status': 'ok'}


@app.post('/api/local/plan')
def plan(request: PlanRequest):
    try:
        sentences = [Sentence(s.id, s.startMs, s.endMs, s.text) for s in request.sentences]
        return {'candidates': select(sentences, request.topic, request.targetSec, request.requiredKeyword)}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
