"""Logprobs replay for a logprobs-only executor (gemma / llama.cpp).

A transformers engine configured with score_kind='logprobs' (the auditor
replay for a llama.cpp / vLLM executor) must emit logprob top-k pairs —
logprob = logit - logsumexp(full vocabulary) — with score_kind='logprobs'
and no activations, so its Steps match the executor's logprobs Steps and
compare() does not fail 'layer mismatch' / score-kind. The conversion is
tested against a stubbed model (no real weights) with hand-computed
logsumexp, so it runs anywhere torch is available.
"""
import math

import pytest

torch = pytest.importorskip('torch')
from types import SimpleNamespace as NS

from engine import TransformersEngine

VOCAB = 20
# Fixed logits: token i has logit i. Top-16 are tokens 19..4.
LOGITS = [float(i) for i in range(VOCAB)]
LOG_SUM_EXP = math.log(sum(math.exp(v) for v in LOGITS))


def _engine(score_kind):
    engine = TransformersEngine.__new__(TransformersEngine)
    engine.torch = torch
    engine.device = 'cpu'
    engine.score_kind = score_kind
    engine.transformers_version = '4.57.1'
    engine.layers = ()
    engine.hooks = []
    engine.hidden = {}
    engine.memory_budget = (0, 0, 1 << 60, 0)
    engine.eos_token_ids = {999}

    class FakeModel:
        def __call__(self, input_ids, use_cache=False):
            seq = input_ids.shape[1]
            logits = torch.tensor([LOGITS for _ in range(seq)]).unsqueeze(0)
            return NS(logits=logits)

    class Tokenizer:
        def __call__(self, prompt, return_tensors=None):
            return NS(input_ids=torch.tensor([[1, 2]]))

        def decode(self, tokens, **kwargs):
            return ''.join(chr(65 + t) for t in tokens)

    engine.model = FakeModel()
    engine.tokenizer = Tokenizer()
    return engine


def test_step_emits_logprobs_when_configured():
    engine = _engine('logprobs')
    pairs, activations = engine._step(torch.tensor([[1, 2]]))
    assert activations == {}
    assert len(pairs) == 16
    # Top token 19: logit 19, logprob 19 - logsumexp.
    assert pairs[0][0] == 19
    assert pairs[0][1] == pytest.approx(19.0 - LOG_SUM_EXP, abs=1e-5)
    # Every value is a logprob (<= 0) and the top-16 normalize against the
    # full vocabulary: sum(exp(logprob)) over the top-16 is < 1 (the tail
    # holds the rest), and the full-vocab sum would be 1.
    assert all(v <= 0.0 for _, v in pairs)
    assert pairs[-1][0] == 4
    assert pairs[-1][1] == pytest.approx(4.0 - LOG_SUM_EXP, abs=1e-5)


def test_step_emits_raw_logits_by_default():
    engine = _engine('raw-logits')
    pairs, activations = engine._step(torch.tensor([[1, 2]]))
    assert activations == {}
    assert pairs[0] == (19, 19.0)
    assert pairs[-1] == (4, 4.0)


def test_replay_steps_carry_logprobs_kind_and_no_activations():
    engine = _engine('logprobs')
    steps = engine.replay('prompt', 0, [7, 8])
    assert len(steps) == 2
    for step in steps:
        assert step.score_kind == 'logprobs'
        assert step.activations == {}
        assert step.topk[0][1] == pytest.approx(19.0 - LOG_SUM_EXP, abs=1e-5)
    assert [s.token for s in steps] == [7, 8]


def test_score_forced_emits_logprobs():
    engine = _engine('logprobs')
    steps = engine.score_forced('prompt', 0, [7, 8])
    assert len(steps) == 2
    for step in steps:
        assert step.score_kind == 'logprobs'
        assert step.activations == {}
        assert step.topk[0][1] == pytest.approx(19.0 - LOG_SUM_EXP, abs=1e-5)


def test_capabilities_reflect_logprobs_evidence():
    engine = _engine('logprobs')
    caps = engine.capabilities()
    assert caps.score_kind == 'logprobs'
    assert caps.evidence_levels == ('topk-logprobs',)
    assert caps.max_top_k == 16
    raw = _engine('raw-logits')
    caps = raw.capabilities()
    assert caps.score_kind == 'raw-logits'
    assert caps.evidence_levels == ('full',)


def test_invalid_score_kind_rejected():
    # The guard is the first statement in __init__, before any model load,
    # so a bogus kind fails fast without touching the filesystem.
    with pytest.raises(ValueError, match='unsupported engine score kind'):
        TransformersEngine('/nonexistent/model/path', score_kind='bogus')
