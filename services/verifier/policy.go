// The numeric audit policy rules live in services/auditpolicy (a leaf
// package). This file re-exports them so existing callers — the worker,
// the auditor, and the policy tests — keep the verifier API unchanged.
// The chain's set_audit_policy handler imports auditpolicy directly:
// the chain cannot import this package (verifier imports services/ledger,
// which imports the chain — that edge would be an import cycle).
package verifier

import (
	auditpolicy "ember/services/auditpolicy"
	pb "ember/proto"
)

// GPUProfile is the execution profile that uses the rank-probability metric.
const GPUProfile = auditpolicy.GPUProfile

// ValidateNumericPolicy validates a genesis-embedded numeric audit policy.
// See auditpolicy.ValidateNumericPolicy for the rules.
func ValidateNumericPolicy(g *pb.ChainGenesis) error {
	return auditpolicy.ValidateNumericPolicy(g)
}

// ValidatePolicyLayerBounds checks every policy layer index against the
// model's manifest. See auditpolicy.ValidatePolicyLayerBounds.
func ValidatePolicyLayerBounds(policy *pb.NumericAuditPolicy, manifest *pb.ModelManifest) error {
	return auditpolicy.ValidatePolicyLayerBounds(policy, manifest)
}
