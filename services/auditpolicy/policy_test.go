package auditpolicy

import (
	"testing"

	pb "ember/proto"
)

// The gemma-4-31B backfill shape (POLICY-DESIGN.md): a llamacpp profile with
// no embedded policy, backfilled with union-interval-v1, top_k 16, layers
// 0/29/59, one observe band.
func TestGemmaBackfillPolicyValid(t *testing.T) {
	g := &pb.ChainGenesis{ChainId: "ember-gemma-4-31b-it-heretic-v1", ExecutionProfileVer: "llamacpp-gemma-4-31b-q4km-v1"}
	if err := ValidateNumericPolicy(g); err != nil {
		t.Fatal("genesis without a policy must stay valid (pre-policy carve-out)", err)
	}
	g.NumericAuditPolicy = &pb.NumericAuditPolicy{
		Metric: "union-interval-v1",
		Bands: []*pb.ToleranceBand{{
			ProducerEngine:  "llama.cpp/unknown|torch=",
			ProducerDevice:  "remote",
			ReferenceEngine: "transformers/4.57.1|torch=2.5.1+cu124",
			ReferenceDevice: "cuda",
			Tolerance:       0.05,
			Mode:            "observe",
		}},
		Layers:         []string{"0", "29", "59"},
		TopK:           16,
		CalibrationRef: make([]byte, 32),
	}
	if err := ValidateNumericPolicy(g); err != nil {
		t.Fatal("gemma backfill policy rejected", err)
	}
	if err := ValidatePolicyLayerBounds(g.NumericAuditPolicy, &pb.ModelManifest{TotalLayers: 60}); err != nil {
		t.Fatal("gemma layers rejected against a 60-layer manifest", err)
	}
	// The same policy with a cross-runtime enforce band must fail.
	g.NumericAuditPolicy.Bands[0].Mode = "enforce"
	if ValidateNumericPolicy(g) == nil {
		t.Fatal("cross-runtime enforce band accepted")
	}
	t.Log("gemma backfill policy valid; cross-runtime enforce still forbidden")
}

func TestPolicyLayerBounds(t *testing.T) {
	policy := &pb.NumericAuditPolicy{Layers: []string{"0", "29", "59"}}
	if err := ValidatePolicyLayerBounds(policy, &pb.ModelManifest{TotalLayers: 60}); err != nil {
		t.Fatal(err)
	}
	if err := ValidatePolicyLayerBounds(policy, &pb.ModelManifest{TotalLayers: 59}); err == nil {
		t.Fatal("layer 59 accepted against a 59-layer manifest")
	}
	if err := ValidatePolicyLayerBounds(policy, &pb.ModelManifest{TotalLayers: 0}); err != nil {
		t.Fatal("manifest without layer info rejected")
	}
	if err := ValidatePolicyLayerBounds(&pb.NumericAuditPolicy{Layers: []string{"x"}}, &pb.ModelManifest{TotalLayers: 60}); err == nil {
		t.Fatal("non-numeric layer accepted")
	}
	t.Log("gemma layers 0/29/59 pass a 60-layer manifest; 59-layer and non-numeric rejected")
}
