"""transformers_audit_config: the JOIN rule for a transformers auditor engine.

A transformers agent joining a profile gets the policy layers as its hook
set — except when the profile's executor is logprobs-only (llama.cpp /
vLLM HTTP engine), in which case it must hook no layers and emit logprobs,
so its replay Steps match the executor's logprobs Steps.
"""
from ember_pb2 import ChainGenesis

from agent.join import transformers_audit_config


def _genesis(execution_profile_ver, layers=None):
    g = ChainGenesis(chain_id='model', execution_profile_ver=execution_profile_ver)
    if layers is not None:
        g.numeric_audit_policy.metric = 'union-interval-v1'
        g.numeric_audit_policy.layers.extend(layers)
        g.numeric_audit_policy.top_k = 16
        g.numeric_audit_policy.calibration_ref = bytes(32)
    return g


def test_llamacpp_executor_gets_no_hooks_and_logprobs():
    config = transformers_audit_config(_genesis('llamacpp-gemma-4-31b-q4km-v1', ['0', '29', '59']))
    assert config == {'layers': (), 'score_kind': 'logprobs'}


def test_vllm_executor_gets_no_hooks_and_logprobs():
    config = transformers_audit_config(_genesis('vllm-qwen2.5-1.5b-v1', ['0', '11', '23']))
    assert config == {'layers': (), 'score_kind': 'logprobs'}


def test_transformers_executor_keeps_policy_layers():
    config = transformers_audit_config(_genesis('transformers-qwen2.5-1.5b-v1', ['0', '11', '23']))
    assert config == {'layers': (0, 11, 23)}


def test_pipeline_executor_keeps_policy_layers():
    config = transformers_audit_config(_genesis('transformers-qwen2.5-pipeline-gpu-v3', ['0', '11', '23']))
    assert config == {'layers': (0, 11, 23)}


def test_no_policy_and_no_profile_keeps_defaults():
    # A genesis with no policy and no execution profile: no layers to set
    # and no HTTP executor to match, so the engine keeps its defaults
    # (the legacy 'v1' transformers profile behaves the same way).
    config = transformers_audit_config(_genesis(''))
    assert config == {}
    config = transformers_audit_config(_genesis('v1'))
    assert config == {}
