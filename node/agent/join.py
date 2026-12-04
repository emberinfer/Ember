"""Signed, pinned-cert node enrollment over the outbound tunnel."""
import base64
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import subprocess
import time
import copy
import threading

from .multihome import Claims, Registration, Sessions, coordinators

import grpc
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ember_core import digest, join_challenge, node_id, sign, verify
from ember_pb2 import ChainGenesis, ModelManifest, ResourceProfile, TunnelFrame
from engine import MockEngine, load_engine, require_full_evidence
from fetcher import fetch, verify_local, fetch_sources
from pinned_tls import pinned_channel

from . import Agent
from .health import start_health_server
from .reconnect import DisconnectLog, ReconnectBackoff


CHAIN_QUERY_ATTEMPTS = 4
CHAIN_QUERY_BASE_DELAY_SECONDS = 1.0


class ProfileAssertion(grpc.StreamStreamClientInterceptor):
    """Bind every reconnect's initial JOIN to the caller's selected profile."""
    def __init__(self, profile_id, genesis_sha256=None):
        self.payload = json.dumps(dict(profile_id=profile_id,
            genesis_sha256=genesis_sha256 or '')).encode()

    def intercept_stream_stream(self, continuation, details, requests):
        def asserted():
            for frame in requests:
                if frame.kind == 'join':
                    frame.payload = self.payload
                yield frame
        return continuation(details, asserted())


def _model_eos_token_ids(model_path):
    """Derive all locally configured EOS IDs without requiring a tokenizer."""
    if not model_path:
        return None
    root = Path(model_path).expanduser()
    ids = set()
    for name in ('generation_config.json', 'config.json'):
        try:
            value = json.loads((root / name).read_text()).get('eos_token_id')
        except (OSError, ValueError, AttributeError):
            continue
        values = value if isinstance(value, list) else [value]
        ids.update(token for token in values if type(token) is int and token >= 0)
    try:
        from transformers import AutoTokenizer
        token = AutoTokenizer.from_pretrained(
            root, local_files_only=True, trust_remote_code=False).eos_token_id
        if type(token) is int and token >= 0:
            ids.add(token)
    except Exception:
        pass
    return sorted(ids) or None


def identity(state):
    state = Path(state)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state / 'identity.key'
    if not path.exists():
        key = Ed25519PrivateKey.generate()
        raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                serialization.NoEncryption())
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as writer:
            writer.write(raw)
    if path.stat().st_mode & 0o077:
        raise ValueError('identity.key must have mode 0600')
    key = Ed25519PrivateKey.from_private_bytes(path.read_bytes())
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return key, node_id(public)


def resolve_scheme_hash(args, environ=None):
    """Return the pinned scheme hash for this join.

    The --scheme-hash flag wins.  When it is absent, fall back to
    EMBER_SCHEME_HASH from the process environment -- which is where
    the node config file lands it when the ember-role launcher sources
    that file -- and record the value on args so every later consumer
    (resource profile, receipts) sees the same pin.  Returns None when
    neither source provides one.
    """
    pinned = getattr(args, 'scheme_hash', None)
    if pinned:
        return pinned
    environ = os.environ if environ is None else environ
    value = environ.get('EMBER_SCHEME_HASH') or None
    if value:
        args.scheme_hash = value
    return value


def transformers_audit_config(genesis):
    """Engine config for a transformers agent joining a profile.

    The policy layers are the canonical audit layer set — except when the
    profile's executor is logprobs-only (a llama.cpp or vLLM HTTP engine).
    Such an executor emits no activations, so an auditor replaying it must
    hook no layers (layers=()) and emit logprobs (score_kind='logprobs'):
    any hooked layer makes compare() fail 'layer mismatch', and a raw-logits
    replay fails the score-kind check. The policy layers are NOT discarded
    — they remain the canonical audit layer set on the chain record — they
    are simply not the replay's hook set here. Any other executor (a
    transformers or pipeline one, or the legacy 'v1' transformers profile)
    produces full evidence, so the policy layers stand.
    """
    config = {}
    if genesis.HasField('numeric_audit_policy'):
        config['layers'] = tuple(map(int, genesis.numeric_audit_policy.layers))
    if (genesis.execution_profile_ver or '').startswith(('llamacpp', 'vllm')):
        config['layers'] = ()
        config['score_kind'] = 'logprobs'
    return config


def join(args):
    resolve_scheme_hash(args)
    peers = coordinators(args.coordinator, args.tls_fingerprint)
    # Create the identity before threads start (exclusive key creation).
    _, ident = identity(args.state_dir)
    target = getattr(args, 'stake_target', None)
    if target is not None:
        if target < 1:
            raise ValueError('stake target must be positive')
        if not args.chain_rpc or not args.chain_cli or not args.ledger_chain_id:
            raise ValueError('stake target requires --chain-rpc, --chain-cli and --ledger-chain-id')
        if _chain_json_with_retry(args.chain_cli, args.chain_rpc, '/parameters')['chain_id'] != args.ledger_chain_id:
            raise ValueError('ledger chain ID mismatch')
        attempt = 0
        while True:
            try:
                account = _registration_account(args, ident)
                break
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                _registration_retry_delay(attempt, exc)
                attempt += 1
        _ensure_stake(args, Path(args.state_dir) / 'identity.key', ident, account, target)
    shared = dict(claims=Claims(), registration=Registration(),
                  initialization=Registration(), runtime={},
                  sessions=Sessions([address for address, _ in peers]))
    shared['nonce_lock'] = threading.Lock()
    shared['execution_lock'] = threading.Lock()
    shared['spot_tx_lock'] = threading.Lock()
    if getattr(args, 'chain_rpc', None) and getattr(args, 'spot_gateway_url', None) and getattr(args, 'spot_spool_dir', None):
        from auditor.spot_patrol import start
        key, ident = identity(args.state_dir)
        patrol_agent = Agent(ident, None, key=key)
        patrol_agent.chain_args = args
        patrol_agent.spot_tx_lock = shared.setdefault('spot_tx_lock', threading.Lock())
        start(patrol_agent)
    shared['renewal'] = Registration()
    for address, _ in peers:
        shared['sessions'].update(address, False)
    shared['nonces'] = None
    if len(peers) == 1:
        opts = copy.copy(args)
        opts.coordinator, opts.tls_fingerprint = peers[0]
        return _join_single(opts, shared)
    threads = []
    def run(opts):
        backoff = ReconnectBackoff()
        failure_log = DisconnectLog()
        while True:
            try:
                _join_single(opts, shared)
            except Exception as exc:
                failure_log.emit(f'MULTIHOME session failed peer={opts.coordinator}: {exc}', time.monotonic())
                shared['sessions'].update(opts.coordinator, False)
                time.sleep(backoff.next_delay())
    for index, (address, pin) in enumerate(peers):
        opts = copy.copy(args)
        opts.coordinator, opts.tls_fingerprint = address, pin
        # Only one process health listener and liveness sender.
        if index:
            opts.health_listen = ''
            opts.liveness_enabled = False
        thread = threading.Thread(target=run, args=(opts,), daemon=True)
        threads.append(thread)
        thread.start()
    for thread in threads:
        thread.join()


def _validate_image_pins(manifest, pins):
    """Match signed assets, allowing only the legacy bare UNet config name."""
    error = 'signed image manifest differs from pinned SD1.5 assets'
    published = {}
    for artifact in manifest.artifacts:
        if artifact.name in published:
            raise ValueError(error)
        published[artifact.name] = artifact.sha256.hex()
    for name, expected in pins.items():
        if name in published:
            if published[name] != expected:
                raise ValueError(error)
            continue
        if (Path(name).name != 'config.json' or
                published.get('config.json') != expected):
            raise ValueError(error)
        config_hash = getattr(manifest, 'config_hash', None)
        if config_hash is not None and published['config.json'] != config_hash.hex():
            raise ValueError(error)


def _join_single(args, shared):
    if getattr(args, 'liveness_threshold', 300) <= 0 or not math.isfinite(getattr(args, 'liveness_poll', 10)) or getattr(args, 'liveness_poll', 10) <= 0:
        raise ValueError('liveness threshold and poll must be positive and finite')
    generation_timeout = getattr(args, 'generation_timeout', 300)
    if not math.isfinite(generation_timeout) or generation_timeout <= 0:
        raise ValueError('generation timeout must be finite and positive')
    key, ident = identity(args.state_dir)
    address = args.coordinator
    host = address.rsplit(':', 1)[0]
    if not args.tls_fingerprint and not (args.insecure_localhost and host in ('127.0.0.1', 'localhost', '::1')):
        raise ValueError('TLS fingerprint required (plaintext only with --insecure-localhost on loopback)')
    agent = Agent(ident, MockEngine(), key=key,
                  authorized_schedulers=getattr(args, 'scheduler_id', ()),
                  scheduler_nonce_path=Path(args.state_dir) / 'scheduler-nonces.json')
    if getattr(args, 'image_transport', None) is not None:
        agent.image_transport = args.image_transport
    with shared['nonce_lock']:
        if shared['nonces'] is None:
            shared['nonces'] = agent.scheduler_nonces
        agent.scheduler_nonces = shared['nonces']
    agent.scheduler_lock = shared['nonce_lock']
    agent.claims = shared['claims']
    agent.execution_lock = shared['execution_lock']
    agent.spot_tx_lock = shared.setdefault('spot_tx_lock', threading.Lock())
    agent.session_status = lambda ready: shared['sessions'].update(address, ready)
    health_listen = getattr(args, 'health_listen', '')
    if health_listen:
        shared.setdefault('health', Registration()).ensure(
            lambda: start_health_server(agent, health_listen, shared['sessions']))
    loaded_anchor = None
    def authenticate(frame):
        nonlocal loaded_anchor
        data = json.loads(frame.payload)
        genesis_raw = base64.b64decode(data['genesis'], validate=True)
        manifest_raw = base64.b64decode(data['manifest'], validate=True)
        genesis = ChainGenesis.FromString(genesis_raw)
        manifest = ModelManifest.FromString(manifest_raw)
        verify(genesis)
        verify(manifest)
        if genesis.signer != manifest.signer or genesis.chain_id != args.chain or manifest.chain_id != args.chain or digest(manifest) != genesis.model_manifest_root:
            raise ValueError('genesis/manifest chain or hash mismatch')
        from content_policy import from_manifest
        agent.content_policy = from_manifest(genesis, manifest)
        anchor = (genesis_raw, manifest_raw)
        if getattr(args, 'genesis_sha256', None):
            if hashlib.sha256(anchor[0]).hexdigest() != args.genesis_sha256.lower():
                raise ValueError('seed genesis hash differs from pinned release')
        if getattr(args, 'manifest_sha256', None):
            if hashlib.sha256(anchor[1]).hexdigest() != args.manifest_sha256.lower():
                raise ValueError('seed manifest hash differs from pinned release')
        if loaded_anchor is not None and anchor != loaded_anchor:
            raise ValueError('signed genesis or manifest changed during reconnect')
        if getattr(args, 'chain_rpc', None):
            from .trust import check_model_trust
            trust_state = _chain_state_with_retry(args.chain_cli, args.chain_rpc, args.chain, ident)
            if trust_state['parameters']['chain_id'] != args.ledger_chain_id:
                raise ValueError('ledger chain ID mismatch')
            check_model_trust(trust_state, args.chain, getattr(args, 'trust_policy', None))
            def refresh_trust():
                current = _chain_state_with_retry(args.chain_cli, args.chain_rpc, args.chain, ident)
                if current['parameters']['chain_id'] != args.ledger_chain_id:
                    raise ValueError('ledger chain ID mismatch')
                check_model_trust(current, args.chain, getattr(args, 'trust_policy', None))
            agent.check_trust = refresh_trust
        def initialize_runtime():
            if args.engine == 'diffusers-t2i':
                if not args.model_path or not getattr(args, 'image_calibration', None):
                    raise ValueError('image JOIN requires pinned weights and calibration references')
                if not getattr(args, 'image_transport', None) and not (
                        getattr(args, 'no_exec', False) and getattr(args, 'no_audit', False)):
                    raise ValueError('image JOIN requires operator-pinned gateway transport')
                if not getattr(args, 'no_audit', False) and not getattr(args, 'image_pixel_policy', None):
                    raise ValueError('image audit JOIN requires pinned T4 pixel policy')
                from engine.adapters.diffusers_t2i import ASSETS
                pins = json.loads(ASSETS.read_text())['files']
                _validate_image_pins(manifest, pins)
                calibration = json.loads(Path(args.image_calibration).read_text())
                if genesis.execution_profile_ver != 'diffusers-sd1.5-fp32-v2':
                    raise ValueError('image execution profile differs from signed genesis')
                if not getattr(args, 'chain_rpc', None):
                    raise ValueError('image JOIN requires finalized published profile')
                image_model = _chain_json(args.chain_cli, args.chain_rpc, '/model/' + args.chain)
                resolutions = [(r['height'], r['width']) for r in image_model['image_profile']['allowed_resolutions']]
                agent.engine = load_engine('diffusers-t2i', model_path=args.model_path,
                    device='cpu' if args.device == 'auto' else args.device, calibration=calibration,
                    resolutions=resolutions)
            elif args.engine == 'transformers':
                root = Path(args.model_path).expanduser() if args.model_path else Path.home() / 'models/Qwen2.5-1.5B-Instruct'
                for artifact in manifest.artifacts:
                    try:
                        verify_local(artifact, root)
                    except FileNotFoundError:
                        fetch_sources(artifact, root, manifest.sources) if manifest.sources else fetch(artifact, root)
                # A logprobs-only executor (llama.cpp / vLLM HTTP engine)
                # emits no activations, so an auditor replaying it with a
                # transformers engine must hook no layers and emit logprobs:
                # any hooked layer makes compare() fail 'layer mismatch'
                # (the executor's Steps carry an empty activation set), and
                # a raw-logits replay fails the score-kind check. The policy
                # layers stay the canonical audit layer set; they are not
                # the replay's hook set here. A transformers (or pipeline)
                # executor produces full evidence, so the policy layers stand.
                config = transformers_audit_config(genesis)
                agent.engine = load_engine('transformers', model_path=str(root), device=args.device,
                                           tamper=getattr(args, 'tamper', False), **config)
            elif args.engine == 'pipeline':
                if not manifest.shards or not args.stage or not args.scheduler_key_file:
                    raise ValueError('pipeline manifest, stages and scheduler key are required')
                root = Path(args.model_path).expanduser() if args.model_path else Path.home() / 'models/Qwen2.5-1.5B-Instruct'
                shard_artifacts = {name for shard in manifest.shards for name in shard.artifacts}
                for artifact in manifest.artifacts:
                    if artifact.name not in shard_artifacts:
                        verify_local(artifact, root)
                agent.engine = load_engine('pipeline', model_path=str(root), stages=args.stage,
                                           scheduler_key_file=args.scheduler_key_file,
                                           manifest=manifest)
            elif args.engine in ('llamacpp', 'vllm'):
                if manifest.sources:
                    root = (Path(args.model_path).expanduser() if args.model_path else
                            Path(args.state_dir) / 'weights' / args.chain)
                    for artifact in manifest.artifacts:
                        try:
                            verify_local(artifact, root)
                        except FileNotFoundError:
                            fetch_sources(artifact, root, manifest.sources)
                agent.engine = load_engine(args.engine, endpoint=args.engine_endpoint,
                    model=args.engine_model, server_version=args.engine_version,
                    api_key=os.environ.get('EMBER_ENGINE_API_KEY'),
                    eos_token_ids=_model_eos_token_ids(getattr(args, 'model_path', None)))
            elif manifest.artifacts:
                raise ValueError('mock engine cannot claim a real-weight chain')
            if manifest.artifacts and args.engine != 'diffusers-t2i':
                caps = agent.engine.capabilities()
                if 'full' in caps.evidence_levels:
                    require_full_evidence(agent.engine)
                elif not (caps.score_kind == 'logprobs' and 'topk-logprobs' in caps.evidence_levels and caps.max_top_k >= 16):
                    raise ValueError('engine cannot produce full or logprob audit evidence')
            agent.engine.generation_timeout_seconds = generation_timeout
            from .contribution import configure
            agent.contribution = configure(args, agent.engine, args.chain)
            shared['runtime'].update(engine=agent.engine, contribution=agent.contribution, anchor=anchor)
        shared['initialization'].ensure(initialize_runtime)
        runtime = shared['runtime']
        if runtime['anchor'] != anchor:
            raise ValueError('gateway genesis/manifest differs from process anchor')
        agent.engine, agent.contribution = runtime['engine'], runtime['contribution']
        loaded_anchor = anchor
        answers = data['questions']  # Fixed benchmark: echo questions, not an inference proof.
        observed = hashlib.sha256(b''.join(a.encode() + b'\x00' for a in answers)).digest()
        def profile():
            runtime = agent.engine.resource_metadata()
            p = ResourceProfile(node_id=ident, chain_id=args.chain, gpu=agent.engine.device,
                memory_bytes=os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE'),
                engine_ver=args.engine + '-v1', benchmark_result_ref=observed,
                expires_unix=int(time.time()) + 240, manifest_root=genesis.model_manifest_root,
                execution_profile_ver=genesis.execution_profile_ver,
                requested_device=runtime.get('requested_device', ''),
                actual_device=runtime.get('actual_device', agent.engine.device),
                device_reason=runtime.get('device_reason', ''),
                torch_version=runtime.get('torch_version', ''),
                transformers_version=runtime.get('transformers_version', ''),
                cuda_version=runtime.get('cuda_version', ''),
                accelerator_name=runtime.get('accelerator_name', ''),
                available_memory_bytes=runtime.get('available_memory_bytes', 0),
                shard_parameters_hash=runtime.get('shard_parameters_hash', b''),
                engine_capabilities=agent.engine.capabilities().to_proto())
            p.contribution.CopyFrom(agent.contribution.signal())
            from .registration_roles import opt_outs
            availability = opt_outs(args, p.engine_capabilities)
            args.no_audit, args.no_exec = availability['no_audit'], availability['no_exec']
            if getattr(args, 'audit_role', False):
                p.engine_capabilities.roles.append('auditor')
            scheme_hash = getattr(args, 'scheme_hash', None)
            if scheme_hash:
                p.scheme_hash = bytes.fromhex(scheme_hash)
                if len(p.scheme_hash) != 32:
                    raise ValueError('scheme hash must be 32 bytes')
            from .gpu_budget import declared_budget
            budget = declared_budget(runtime, agent.engine)
            if budget is not None:
                p.gpu_budget.CopyFrom(budget)
            sign(p, key)
            return p
        agent.profile = profile
        agent.chain_args = args
        agent.genesis_bytes = anchor[0]
        args._contribution_policy = agent.contribution.policy
        signed_profile = profile()
        if getattr(args, 'chain_rpc', None):
            try:
                signed_profile = shared['registration'].ensure(lambda: register_profile(
                    args, Path(args.state_dir), ident, signed_profile),
                    valid=lambda p: p.expires_unix > int(time.time()) + 30)
                shared['renewal'].ensure(lambda: start_registration_renewal(
                    args, Path(args.state_dir), ident, profile, shared['registration']))
            except Exception as exc:
                # A failed registration refresh must not kill the node: any
                # earlier registration stays active on-chain, and the next
                # reconnect retries the refresh.
                print(f'REGISTER retry deferred: {exc}', flush=True)
        proof = {'profile': base64.b64encode(signed_profile.SerializeToString(deterministic=True)).decode(),
                 'signature': base64.b64encode(key.sign(join_challenge(base64.b64decode(data['nonce'])))).decode(),
                 'answers': answers}
        return TunnelFrame(node_id=ident, kind='authenticate', payload=json.dumps(proof).encode())

    def channel_factory(target):
        channel = pinned_channel(target, args.tls_fingerprint) if args.tls_fingerprint else grpc.insecure_channel(target)
        return grpc.intercept_channel(channel, ProfileAssertion(args.chain, getattr(args, 'genesis_sha256', None)))

    if getattr(args, 'chain_rpc', None) and getattr(args, 'liveness_enabled', True):
        threading.Thread(target=send_liveness, args=(args, Path(args.state_dir), ident),
                         daemon=True).start()
    agent.serve(address, channel_factory=channel_factory, authenticate=authenticate)


def register_profile(args, state, ident, profile):
    register_on_chain(args, state, ident, profile)
    return profile


def renew_registration_once(args, state, ident, profile, registration):
    current = _chain_json(args.chain_cli, args.chain_rpc, '/node/' + ident) or {}
    height = _chain_height(args.chain_rpc)
    if (int(current.get('expires_height', 0)) <= height + 2 or
            getattr(registration.result, 'expires_unix', float('inf')) <= time.time() + 30):
        registration.invalidate()
        registration.ensure(lambda: register_profile(args, state, ident, profile()))
        print(f'REGISTER renewed node={ident} height={height}', flush=True)


def start_registration_renewal(args, state, ident, profile, registration):
    def watch():
        while True:
            time.sleep(10)
            try:
                renew_registration_once(args, state, ident, profile, registration)
            except Exception as exc:
                print(f'REGISTER renewal retry deferred: {exc}', flush=True)
    threading.Thread(target=watch, daemon=True, name='registration-renewal').start()


def _chain_json(cli, rpc, path):
    raw = subprocess.check_output([cli, 'query', '--rpc', rpc, '--path', path],
                                  text=True, timeout=30, stderr=subprocess.PIPE)
    return json.loads(raw)


def _chain_json_with_retry(cli, rpc, path):
    # Reuse register_on_chain's four-attempt bound and its/LIVENESS's 1s base
    # and retry log style, with exponential backoff. Unlike background liveness,
    # authentication must answer or fail, so it cannot retry forever.
    for attempt in range(CHAIN_QUERY_ATTEMPTS):
        try:
            return _chain_json(cli, rpc, path)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
                OSError, json.JSONDecodeError) as exc:
            # Includes FileNotFoundError: even configuration failures stay bounded
            # and retain their original exception/reporting semantics.
            if attempt == CHAIN_QUERY_ATTEMPTS - 1:
                print(f'AUTH chain query failed after {CHAIN_QUERY_ATTEMPTS} attempts: '
                      f'{path}: {exc}', flush=True)
                raise
            print(f'AUTH chain query retry {attempt + 1}/{CHAIN_QUERY_ATTEMPTS}: '
                  f'{path}: {exc}', flush=True)
            time.sleep(CHAIN_QUERY_BASE_DELAY_SECONDS * 2 ** attempt)



def _rpc_json(rpc, path):
    import urllib.request
    with urllib.request.urlopen(rpc.rstrip('/') + path, timeout=10) as resp:
        return json.loads(resp.read().decode())


def _chain_height(rpc):
    # Prefer /status: some public RPC endpoints answer /abci_info with
    # 404 while /status stays available. Fall back to /abci_info when
    # /status fails, and fail loudly if neither works: a guessed height
    # (for example 0) corrupts registration expiry windows and produces
    # transactions that are already expired when broadcast.
    errors = []
    try:
        doc = _rpc_json(rpc, '/status')
        return int(doc['result']['sync_info']['latest_block_height'])
    except Exception as exc:
        errors.append(f'/status: {exc}')
    try:
        doc = _rpc_json(rpc, '/abci_info')
        return int(doc['result']['response']['last_block_height'])
    except Exception as exc:
        errors.append(f'/abci_info: {exc}')
    raise RuntimeError(f'could not determine chain height from RPC {rpc}: '
                       + '; '.join(errors))


def _chain_state_targeted(cli, rpc, chain_id, ident):
    # Minimal state view assembled from targeted
    # queries rather than the full state.
    # governors/endorsements stay empty and fail closed in
    # check_model_trust when the local policy does not pin a publisher.
    state = {'parameters': _chain_json(cli, rpc, '/parameters'),
             'models': {}, 'governors': {}, 'endorsements': {},
             'nodes': {}, 'height': 0}
    if chain_id:
        state['models'][chain_id] = _chain_json(cli, rpc, '/model/' + chain_id)
    if ident:
        try:
            state['nodes'][ident] = _chain_json(cli, rpc, '/node/' + ident)
        except Exception:
            pass
    try:
        state['height'] = _chain_height(rpc)
    except Exception as exc:
        # Height is not best-effort: callers derive registration expiry
        # from it, so a missing height must fail loudly instead of
        # silently continuing with height 0 and an already-expired
        # registration action.
        print(f'AUTH chain height query failed: {exc}', flush=True)
        raise
    return state


def _chain_state_with_retry(cli, rpc, chain_id, ident):
    # Same four-attempt bound/backoff as _chain_json_with_retry, applied
    # to the targeted state view.
    for attempt in range(CHAIN_QUERY_ATTEMPTS):
        try:
            return _chain_state_targeted(cli, rpc, chain_id, ident)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
                OSError, json.JSONDecodeError, RuntimeError) as exc:
            if attempt == CHAIN_QUERY_ATTEMPTS - 1:
                print(f'AUTH chain query failed after {CHAIN_QUERY_ATTEMPTS} attempts: '
                      f'targeted state: {exc}', flush=True)
                raise
            print(f'AUTH chain query retry {attempt + 1}/{CHAIN_QUERY_ATTEMPTS}: '
                  f'targeted state: {exc}', flush=True)
            time.sleep(CHAIN_QUERY_BASE_DELAY_SECONDS * 2 ** attempt)


def _chain_tx(args, key_path, nonce, action):
    result = subprocess.run([args.chain_cli, 'tx', '--rpc', args.chain_rpc,
                    '--key', str(key_path), '--chain-id', args.ledger_chain_id,
                    '--nonce', str(nonce), '--action', json.dumps(
                        action, separators=(',', ':'))],
                   check=True, timeout=60, text=True, capture_output=True)
    if result.stdout:
        print(result.stdout, end='', flush=True)


def _registration_retry_delay(attempt, exc):
    delay = min(30, 2 ** min(attempt, 5))
    detail = (getattr(exc, 'stderr', None) or '').lower()
    if isinstance(exc, subprocess.TimeoutExpired):
        reason = 'The chain request timed out.'
    elif isinstance(exc, FileNotFoundError):
        reason = 'Cannot find the chain CLI. Check --chain-cli.'
    elif 'account not found' in detail or 'unknown account' in detail:
        reason = 'Account not found on chain. Claim from the faucet first.'
    elif 'insufficient balance' in detail:
        reason = 'Insufficient balance for registration. Fund the account first.'
    elif isinstance(exc, (OSError, subprocess.SubprocessError, json.JSONDecodeError)):
        reason = 'The chain request failed. Check the RPC endpoint and node funding.'
    elif isinstance(exc, ValueError):
        reason = str(exc)
    else:
        reason = 'Registration failed. Enable debug logs for details.'
    logging.getLogger(__name__).debug('Registration failure, CLI stderr=%r', detail, exc_info=exc)
    print(f'REGISTER retry in {delay}s: {reason}', flush=True)
    time.sleep(delay)


class _RegistrationExpired(Exception):
    pass


def _registration_account(args, ident):
    account = _chain_json(args.chain_cli, args.chain_rpc, '/account/' + ident)
    if account is None:
        raise ValueError('Account not found on chain. Claim from the faucet first.')
    return account


def _ensure_stake(args, key_path, ident, account, target):
    amount = target - int(account['stake'])
    if amount <= 0:
        return int(account['nonce'])
    if amount > int(account['balance']):
        raise ValueError(f'insufficient balance to reach stake {target}. Fund the account with '
                         f'{amount - int(account["balance"])} more subunits.')
    _registration_tx(args, key_path, ident, int(account['nonce']),
                     {'type': 'stake', 'amount': amount, '_target_stake': target})
    return int(_registration_account(args, ident)['nonce'])


def _registration_tx(args, key_path, ident, nonce, action):
    """Resolve uncertain broadcasts before replaying an unchanged action.

    The account alone is insufficient: liveness uses the same nonce stream.
    Confirm the exact signed profile and expiry from the committed node view.
    Query failures leave the outcome unknown and never authorize a broadcast.
    """
    pending = False
    attempt = 0
    while True:
        try:
            if pending:
                if action['type'] == 'stake':
                    account = _registration_account(args, ident)
                    if int(account['stake']) >= action['_target_stake']:
                        return
                    action = dict(action, amount=action['_target_stake'] - int(account['stake']))
                else:
                    registration = _chain_json(args.chain_cli, args.chain_rpc, '/node/' + ident) or {}
                    if (registration.get('profile') == action['profile'] and
                            int(registration.get('expires_height', 0)) == action['expires_height']):
                        print('REGISTER confirmed on chain after uncertain broadcast', flush=True)
                        return
                    account = _registration_account(args, ident)
                nonce = int(account['nonce'])
                if action['type'] == 'register_node' and _chain_height(args.chain_rpc) >= action['expires_height']:
                    raise _RegistrationExpired('registration action expired before confirmation')
                pending = False
            pending = True
            wire_action = {k: v for k, v in action.items() if k != '_target_stake'}
            _chain_tx(args, key_path, nonce + 1, wire_action)
            return
        except _RegistrationExpired:
            raise
        except Exception as exc:
            _registration_retry_delay(attempt, exc)
            attempt += 1


def register_on_chain(args, state, ident, profile):
    """Keep both standalone and stage registration threads alive until success."""
    attempt = 0
    while True:
        try:
            return _register_on_chain(args, state, ident, profile)
        except Exception as exc:
            _registration_retry_delay(attempt, exc)
            attempt += 1


def _register_on_chain(args, state, ident, profile):
    if not args.chain_cli or not args.ledger_chain_id:
        raise ValueError('chain registration requires --chain-cli and --ledger-chain-id')
    key_path = state / 'identity.key'
    account = _registration_account(args, ident)
    model = _chain_json(args.chain_cli, args.chain_rpc, '/model/' + profile.chain_id)
    if (getattr(args, 'genesis_sha256', None) and
            model['genesis_hash'].lower() != args.genesis_sha256.lower()):
        raise ValueError('ledger model genesis hash differs from pinned release')
    expected_manifest_hash = (hashlib.sha256(base64.b64decode(model['publication']['manifest'])).hexdigest()
                              if model.get('publication') else model['profile_hash'].lower())
    if (getattr(args, 'manifest_sha256', None) and
            expected_manifest_hash != args.manifest_sha256.lower()):
        raise ValueError('ledger model manifest hash differs from pinned release')
    parameters = _chain_json(args.chain_cli, args.chain_rpc, '/parameters')
    minimum = int(parameters.get('min_node_stake', 1))
    nonce = _ensure_stake(args, key_path, ident, account, minimum)
    chain_state = _chain_state_targeted(args.chain_cli, args.chain_rpc, profile.chain_id, ident)
    prior = chain_state.get('nodes', {}).get(ident)
    for _ in range(30):
        if not prior or int(chain_state['height']) >= int(prior['registered_at']) + 2:
            break
        time.sleep(0.5)
        chain_state = _chain_state_targeted(args.chain_cli, args.chain_rpc, profile.chain_id, ident)
    ttl = min(int(getattr(args, 'registration_ttl', 200000)),
              int(parameters.get('registration_ttl_blocks', 100)))
    if ttl < 2:
        raise ValueError('registration TTL must be at least two blocks')
    from .registration_roles import opt_outs
    action = {'type': 'register_node',
              **opt_outs(args, profile.engine_capabilities),
              'profile': base64.b64encode(profile.SerializeToString(
                  deterministic=True)).decode(),
              'expires_height': int(chain_state['height']) + ttl,
              **({'caps': {'profiles': args._contribution_policy['profiles'],
                            'global': args._contribution_policy['global']}}
                 if hasattr(args, '_contribution_policy') else {})}
    _registration_tx(args, key_path, ident, nonce, action)


def liveness_due(height, last_proof, window, threshold=300, minimum=60):
    elapsed = height - last_proof
    return elapsed >= max(1, minimum) and window - elapsed < threshold


def send_liveness(args, state, ident, stop=None):
    """Block-height cadence; RPC failure retries without advancing local proof state."""
    while stop is None or not stop.is_set():
        try:
            chain = _chain_state_targeted(args.chain_cli, args.chain_rpc, None, ident)
            registration = chain.get('nodes', {}).get(ident)
            try:
                parameters = _chain_json(args.chain_cli, args.chain_rpc, '/parameters')
                policy = parameters.get('liveness', {})
                interval = int(policy.get('proof_interval', 240))
                window = int(policy.get('liveness_window', 960))
                minimum = int(policy.get('proof_min_interval', 60))
            except Exception:
                interval, window, minimum = 240, 960, 60
            height = int(chain['height'])
            last = int(registration.get('last_proof_height', registration['registered_at'])) if registration else height
            if registration and (height - last >= max(minimum, interval, 1) or
                    liveness_due(height, last, window,
                                 getattr(args, 'liveness_threshold', 300), minimum)):
                account = _chain_json(args.chain_cli, args.chain_rpc, '/account/' + ident)
                _chain_tx(args, state / 'identity.key', int(account['nonce']) + 1,
                          {'type': 'prove_liveness', 'node': ident})
        except Exception as exc:
            print(f'LIVENESS retry: {exc}', flush=True)
        if stop is not None:
            stop.wait(getattr(args, 'liveness_poll', 10))
        else:
            time.sleep(getattr(args, 'liveness_poll', 10))
