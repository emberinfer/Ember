// Package auditpolicy validates numeric audit policies. It is a leaf
// package (it imports only core-go, proto and the standard library) on
// purpose: the chain's set_audit_policy handler must validate a backfilled
// policy with the same rules publish-time validation uses, and the chain
// cannot import services/verifier — verifier imports services/ledger,
// which imports the chain, so that edge would be an import cycle.
// services/verifier re-exports these functions, so existing callers there
// are unchanged.
package auditpolicy

import (
	"errors"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"

	core "ember/core-go"
	pb "ember/proto"
)

const GPUProfile = "transformers-qwen2.5-gpu-v1"

var gpuFingerprint = regexp.MustCompile(`^transformers/[^|\s]+\|torch=[^|\s]+\|cuda=[0-9]+\.[0-9]+\|gpu=(gb10|thor|orin|rtx2080ti)$`)
var canonicalLayer = regexp.MustCompile(`^(0|[1-9][0-9]*)$`)

// ValidateNumericPolicy only opts a new profile into the new metric. Legacy
// genesis bytes retain their exact-ID comparator and numeric tolerance.
func ValidateNumericPolicy(g *pb.ChainGenesis) error {
	p := g.NumericAuditPolicy
	gpuProfile := core.IsGPUExecutionProfile(g.ExecutionProfileVer)
	numericProfile := g.ExecutionProfileVer == "transformers-qwen2.5-union-v1" ||
		g.ExecutionProfileVer == "transformers-qwen2.5-s19-x86-v1" ||
		g.ExecutionProfileVer == "transformers-qwen2.5-s21-prep-v1" ||
		g.ExecutionProfileVer == "transformers-qwen2.5-s22-cpu-v1"
	if p == nil {
		if numericProfile || gpuProfile {
			return errors.New("union profile requires signed numeric policy")
		}
		return nil
	}
	pipelineProfile := strings.HasPrefix(g.ExecutionProfileVer, "transformers-qwen2.5-pipeline")
	if p.RangeBand != nil {
		if !pipelineProfile || p.TopK != 16 || len(p.CalibrationRef) != 32 {
			return errors.New("invalid range numeric policy")
		}
		return core.ValidateRangeBand(p.RangeBand)
	}
	metric := "union-interval-v1"
	if gpuProfile {
		metric = "rank-probability-v1"
	}
	if g.ChainId == "ember-qwen2.5-1.5b" || g.ExecutionProfileVer == "" || p.Metric != metric || p.TopK != 16 || len(p.Layers) == 0 || len(p.CalibrationRef) != 32 || len(p.Bands) == 0 {
		return errors.New("invalid or unsupported signed numeric policy")
	}
	previous := ""
	for _, layer := range p.Layers {
		if !canonicalLayer.MatchString(layer) || len(layer) < len(previous) || (len(layer) == len(previous) && layer <= previous) {
			return errors.New("invalid or unsupported signed numeric policy")
		}
		previous = layer
	}
	seen := map[[4]string]bool{}
	for _, b := range p.Bands {
		pair := [4]string{b.ProducerEngine, b.ProducerDevice, b.ReferenceEngine, b.ReferenceDevice}
		if b.ProducerEngine == "" || b.ProducerDevice == "" || b.ReferenceEngine == "" || b.ReferenceDevice == "" || seen[pair] || math.IsNaN(b.Tolerance) || math.IsInf(b.Tolerance, 0) || b.Tolerance <= 0 || (b.Mode != "enforce" && b.Mode != "observe") {
			return errors.New("invalid tolerance band")
		}
		pipelinePair := pipelineProfile && strings.HasPrefix(b.ProducerEngine, "pipeline[") &&
			strings.HasPrefix(b.ReferenceEngine, "transformers/") && b.ProducerDevice == b.ReferenceDevice
		if gpuProfile && (b.ProducerDevice != "cuda" || b.ReferenceDevice != "cuda" ||
			!gpuFingerprint.MatchString(b.ProducerEngine) || !gpuFingerprint.MatchString(b.ReferenceEngine) || b.Tolerance >= 1) {
			return errors.New("GPU bands require pinned CUDA/class fingerprints and tolerance < 1")
		}
		if b.Mode == "enforce" && (b.ProducerEngine != b.ReferenceEngine || b.ProducerDevice != b.ReferenceDevice) && !pipelinePair && !gpuProfile {
			return errors.New("cross-runtime slashing is forbidden in union v1")
		}
		seen[pair] = true
	}
	return nil
}

// ValidatePolicyLayerBounds checks every policy layer index against the
// model's manifest. A manifest with TotalLayers == 0 carries no layer
// information, so the check is skipped (same rule the worker used when
// this check lived in cmd/emberd). Used by the chain's set_audit_policy
// handler and by the worker at startup, so there is exactly one copy.
func ValidatePolicyLayerBounds(policy *pb.NumericAuditPolicy, manifest *pb.ModelManifest) error {
	if manifest.TotalLayers == 0 {
		return nil
	}
	for _, layer := range policy.GetLayers() {
		index, err := strconv.ParseUint(layer, 10, 32)
		if err != nil || index >= uint64(manifest.TotalLayers) {
			return fmt.Errorf("numeric policy layer %q is outside manifest with %d total layers", layer, manifest.TotalLayers)
		}
	}
	return nil
}
