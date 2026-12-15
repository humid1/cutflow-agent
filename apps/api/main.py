"""Local planning API prototype. Do not expose it to untrusted networks."""
from pathlib import Path
import sys

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'packages' / 'planner'))
from planner import Sentence, select
from edit import EditError, build_edit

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


class Caption(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    startMs: int = Field(ge=0)
    endMs: int = Field(gt=0)
    text: str = Field(max_length=5000)


class CaptionOverride(BaseModel):
    cueId: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=100)


class EditRequest(BaseModel):
    durationMs: int = Field(gt=0)
    firstSentenceId: str
    lastSentenceId: str
    requiredKeyword: str = Field(default='', max_length=200)
    layout: str = 'contain'
    sentences: list[TranscriptSentence] = Field(max_length=2000)
    cues: list[Caption] = Field(max_length=5000)
    captionOverrides: list[CaptionOverride] = Field(default_factory=list, max_length=5000)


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


@app.post('/api/local/edit/validate')
def validate_edit(request: EditRequest):
    try:
        sentences = [Sentence(s.id, s.startMs, s.endMs, s.text) for s in request.sentences]
        return build_edit(sentences, [cue.model_dump() for cue in request.cues], request.durationMs,
                          request.firstSentenceId, request.lastSentenceId, request.requiredKeyword,
                          [override.model_dump() for override in request.captionOverrides], request.layout)
    except EditError as exc:
        raise HTTPException(status_code=422, detail={'code': exc.code, 'message': str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={'code': 'INVALID_TRANSCRIPT', 'message': str(exc)}) from exc
