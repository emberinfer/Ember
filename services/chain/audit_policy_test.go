package chain

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"testing"

	core "ember/core-go"
	pb "ember/proto"
	abci "github.com/cometbft/cometbft/abci/types"
	"google.golang.org/protobuf/proto"
)

// The exact policy Phase 1 measured for gemma-4-31B (POLICY-DESIGN.md):
// 60 layers, union-interval-v1, top_k 16, layers 0/29/59 (early/middle/late),
// one observe band (cross-runtime enforce is forbidden by validate_policy),
// tolerance 0.05 (>15x the observed honest cross-runtime distance 0.001-0.003).
func gemmaAuditPolicy() *pb.NumericAuditPolicy {
	return &pb.NumericAuditPolicy{
		Metric: "union-interval-v1",
		Bands: []*pb.ToleranceBand{{
			ProducerEngine:  "llama.cpp/unknown|torch=",
			ProducerDevice:  "remote",
			ReferenceEngine: "transformers/4.57.1|torch=2.5.1+cu124",
			ReferenceDevice: "cuda",
			Tolerance:       0.05,
			Mode:            "observe",
			SegmentKind:     "",
		}},
		Layers:         []string{"0", "29", "59"},
		TopK:           16,
		CalibrationRef: make([]byte, 32),
	}
}

// auditPolicyState returns a state whose test model mirrors gemma's on-chain
// shape: a real signed genesis WITHOUT a numeric audit policy, a signed
// 60-layer manifest, both carried in Publication (the production shape — the
// top-level signed_profile/signed_manifest bytes are empty on the live
// record). The model is validated the same way publish-time validation does.
func auditPolicyState(t *testing.T) (*State, map[string]actor) {
	t.Helper()
	s, a := pricingState(t)
	manifest := &pb.ModelManifest{ChainId: "ember-test-model", TotalLayers: 60}
	if err := core.Sign(manifest, a["governor"].key); err != nil {
		t.Fatal(err)
	}
	mroot, _ := core.Digest(manifest)
	genesis := &pb.ChainGenesis{ChainId: "ember-test-model", ModelManifestRoot: mroot,
		ExecutionProfileVer: "llamacpp-test-v1"}
	if err := core.Sign(genesis, a["governor"].key); err != nil {
		t.Fatal(err)
	}
	gr, _ := proto.Marshal(genesis)
	mr, _ := proto.Marshal(manifest)
	gh := sha256.Sum256(gr)
	pd, _ := core.Digest(genesis)
	model := Model{ID: "ember-test-model", GenesisHash: hex.EncodeToString(gh[:]),
		ProfileHash: hex.EncodeToString(pd),
		Publication: &Publication{Genesis: gr, Manifest: mr,
			Publisher:    a["governor"].id,
			ManifestRoot: hex.EncodeToString(mroot)}}
	if err := validateModelArtifacts(model); err != nil {
		t.Fatal(err)
	}
	s.Models["ember-test-model"] = model
	s.Version = 17
	return s, a
}

func TestSetAuditPolicyBackfillsMissingPolicy(t *testing.T) {
	s, a := auditPolicyState(t)
	before := s.Models["ember-test-model"]
	beforeGenesis := append([]byte(nil), before.Publication.Genesis...)
	beforeHash := before.GenesisHash
	apply(t, s, a["governor"], 1, Action{Type: "set_audit_policy", ModelID: "ember-test-model", AuditPolicy: gemmaAuditPolicy()}, 10)
	m := s.Models["ember-test-model"]
	if m.AuditPolicy == nil || m.AuditPolicy.Metric != "union-interval-v1" || m.AuditPolicy.TopK != 16 ||
		len(m.AuditPolicy.Layers) != 3 || m.AuditPolicy.Layers[0] != "0" || m.AuditPolicy.Layers[1] != "29" || m.AuditPolicy.Layers[2] != "59" {
		t.Fatal("policy not stored", m.AuditPolicy)
	}
	if m.AuditPolicy.Bands[0].Mode != "observe" || m.AuditPolicy.Bands[0].Tolerance != 0.05 {
		t.Fatal("band not stored", m.AuditPolicy.Bands)
	}
	// The signed genesis bytes are never rewritten by a backfill.
	if m.GenesisHash != beforeHash || !bytes.Equal(m.Publication.Genesis, beforeGenesis) {
		t.Fatal("backfill rewrote the signed genesis")
	}
	// A second governor set overwrites the stored policy.
	next := gemmaAuditPolicy()
	next.Bands[0].Tolerance = 0.1
	apply(t, s, a["governor"], 2, Action{Type: "set_audit_policy", ModelID: "ember-test-model", AuditPolicy: next}, 11)
	if s.Models["ember-test-model"].AuditPolicy.Bands[0].Tolerance != 0.1 {
		t.Fatal("second set did not overwrite")
	}
	t.Log("backfilled gemma-shaped policy; genesis hash unchanged; overwrite works")
}

func TestSetAuditPolicyVersionGate(t *testing.T) {
	s, a := auditPolicyState(t)
	s.Version = 16
	rejected(t, s, a["governor"], Action{Type: "set_audit_policy", ModelID: "ember-test-model", AuditPolicy: gemmaAuditPolicy()}, 10)
	if s.Models["ember-test-model"].AuditPolicy != nil {
		t.Fatal("v16 backfill was applied")
	}
	t.Log("set_audit_policy rejected below app version 17")
}

func TestSetAuditPolicyGovernance(t *testing.T) {
	s, a := auditPolicyState(t)
	rejected(t, s, a["payer"], Action{Type: "set_audit_policy", ModelID: "ember-test-model", AuditPolicy: gemmaAuditPolicy()}, 10)
	rejected(t, s, a["governor"], Action{Type: "set_audit_policy", ModelID: "ember-test-model", AuditPolicy: nil}, 10)
	rejected(t, s, a["governor"], Action{Type: "set_audit_policy", ModelID: "ember-no-such-model", AuditPolicy: gemmaAuditPolicy()}, 10)
	if s.Models["ember-test-model"].AuditPolicy != nil {
		t.Fatal("rejected backfill mutated the model")
	}
	t.Log("non-governor, nil policy and unknown model all rejected")
}

func TestSetAuditPolicyValidation(t *testing.T) {
	s, a := auditPolicyState(t)
	bad := func(mut func(p *pb.NumericAuditPolicy)) *pb.NumericAuditPolicy {
		p := gemmaAuditPolicy()
		mut(p)
		return p
	}
	cases := map[string]*pb.NumericAuditPolicy{
		"wrong metric":       bad(func(p *pb.NumericAuditPolicy) { p.Metric = "legacy-exact-v1" }),
		"top_k not 16":       bad(func(p *pb.NumericAuditPolicy) { p.TopK = 8 }),
		"layer out of range": bad(func(p *pb.NumericAuditPolicy) { p.Layers = []string{"0", "29", "60"} }),
		"layer not ordered":  bad(func(p *pb.NumericAuditPolicy) { p.Layers = []string{"29", "0", "59"} }),
		"short calibration":  bad(func(p *pb.NumericAuditPolicy) { p.CalibrationRef = make([]byte, 16) }),
		"cross-runtime enforce": bad(func(p *pb.NumericAuditPolicy) {
			p.Bands[0].Mode = "enforce"
		}),
		"empty bands": bad(func(p *pb.NumericAuditPolicy) { p.Bands = nil }),
	}
	for name, p := range cases {
		rejected(t, s, a["governor"], Action{Type: "set_audit_policy", ModelID: "ember-test-model", AuditPolicy: p}, 10)
		t.Logf("rejected: %s", name)
	}
	if s.Models["ember-test-model"].AuditPolicy != nil {
		t.Fatal("invalid policy was stored")
	}
}

// The governor CLI sends the action as JSON (emberchain-eq tx -action ...).
// The action is decoded with encoding/json into the generated pb struct,
// whose json tags are the ORIGINAL proto field names (snake_case) — so the
// governor script must send snake_case (producer_engine, top_k,
// calibration_ref, segment_kind). protojson camelCase does NOT decode here
// (the multi-word fields are silently dropped), so this test asserts the
// snake_case shape — the exact JSON the Phase 5 governor script will send.
func TestSetAuditPolicyActionJSON(t *testing.T) {
	s, a := auditPolicyState(t)
	raw := []byte(`{"type":"set_audit_policy","model_id":"ember-test-model","audit_policy":{"metric":"union-interval-v1","bands":[{"producer_engine":"llama.cpp/unknown|torch=","producer_device":"remote","reference_engine":"transformers/4.57.1|torch=2.5.1+cu124","reference_device":"cuda","tolerance":0.05,"mode":"observe","segment_kind":""}],"layers":["0","29","59"],"top_k":16,"calibration_ref":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}}`)
	var action Action
	if err := json.Unmarshal(raw, &action); err != nil {
		t.Fatal(err)
	}
	p := action.AuditPolicy
	if p == nil || p.Metric != "union-interval-v1" || p.TopK != 16 || len(p.CalibrationRef) != 32 ||
		len(p.Layers) != 3 || len(p.Bands) != 1 || p.Bands[0].ProducerEngine != "llama.cpp/unknown|torch=" ||
		p.Bands[0].ProducerDevice != "remote" || p.Bands[0].ReferenceEngine != "transformers/4.57.1|torch=2.5.1+cu124" ||
		p.Bands[0].ReferenceDevice != "cuda" || p.Bands[0].Tolerance != 0.05 || p.Bands[0].Mode != "observe" {
		t.Fatalf("action JSON did not decode the policy fully: %+v", p)
	}
	apply(t, s, a["governor"], 1, action, 10)
	if s.Models["ember-test-model"].AuditPolicy == nil {
		t.Fatal("JSON action did not apply")
	}
	// The same policy re-encoded by the chain (encoding/json marshal of the
	// model record) comes back snake_case too, so a readback parses cleanly.
	encoded, err := json.Marshal(s.Models["ember-test-model"])
	if err != nil {
		t.Fatal(err)
	}
	var back Model
	if err := json.Unmarshal(encoded, &back); err != nil {
		t.Fatal(err)
	}
	if back.AuditPolicy == nil || back.AuditPolicy.TopK != 16 || back.AuditPolicy.Bands[0].ProducerEngine != "llama.cpp/unknown|torch=" {
		t.Fatalf("model record did not round-trip the policy: %+v", back.AuditPolicy)
	}
	t.Log("snake_case action JSON decodes fully, applies, and round-trips through the model record")
}

func TestV17ActivationMissedAndWrongRung(t *testing.T) {
	s, _ := testState(t)
	s.Version = 16
	app := &Application{committed: s}
	u := MembershipUpgrade{ChainID: s.Parameters.ChainID, ActivationHeight: 2}
	if err := app.ConfigureMembershipUpgrade(u); err != nil {
		t.Fatal(err)
	}
	if _, err := app.FinalizeBlock(context.Background(), &abci.FinalizeBlockRequest{Height: 3}); err == nil || err.Error() != "v17 activation height missed" {
		t.Fatalf("missed: %v", err)
	}
	app.upgradeFromVersion = 15
	if _, err := app.FinalizeBlock(context.Background(), &abci.FinalizeBlockRequest{Height: 3}); err != nil || app.staged.Version != 16 {
		t.Fatalf("old rung: %v", err)
	}
	s.Version, s.Height = 17, 3
	cold := &Application{committed: s}
	if err := cold.ConfigureMembershipUpgrade(u); err != nil || cold.upgrade != nil {
		t.Fatalf("consumed: %v", err)
	}
	if _, err := cold.FinalizeBlock(context.Background(), &abci.FinalizeBlockRequest{Height: 4}); err != nil || cold.staged.Version != 17 {
		t.Fatalf("restart: %v", err)
	}
}
