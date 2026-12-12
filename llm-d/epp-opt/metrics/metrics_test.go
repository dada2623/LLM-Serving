package metrics

import (
	"context"
	"math"
	"testing"
	"time"

	fwkrequest "github.com/llm-d/llm-d-router/pkg/epp/framework/common/request"
	"github.com/llm-d/llm-d-router/pkg/epp/framework/interface/scheduling"
	"github.com/llm-d/llm-d-router/pkg/epp/metadata"
	"github.com/prometheus/client_golang/prometheus"
	dto "github.com/prometheus/client_model/go"
)

func TestPredictionAndResponseMetrics(t *testing.T) {
	registry := prometheus.NewPedanticRegistry()
	for i := 0; i < 2; i++ {
		if err := Register(registry); err != nil {
			t.Fatal(err)
		}
	}
	ctx := context.Background()
	req := &scheduling.InferenceRequest{
		Body:        &fwkrequest.InferenceRequestBody{Model: "incoming"},
		TargetModel: "target",
		Headers: map[string]string{
			metadata.TTFTSLOHeaderKey: "450",
			metadata.TPOTSLOHeaderKey: "20",
		},
	}
	const name = "metrics-test"
	const kind = "e2e-prediction-pd-profile-handler"

	RecordPrediction(ctx, name, kind, req, 25*time.Millisecond, 500, 20, NoFailure)
	// Even if stale estimate values are accidentally supplied, a failed call
	// contributes only a duration and one bounded failure.
	RecordPrediction(ctx, name, kind, req, 35*time.Millisecond, 999, 999, FailureRequestError)
	RecordResponse(ctx, name, kind, req, 500, 20)

	gathered, err := registry.Gather()
	if err != nil {
		t.Fatal(err)
	}
	families := make(map[string][]*dto.Metric)
	for _, family := range gathered {
		families[family.GetName()] = family.GetMetric()
	}
	for _, want := range []struct {
		name  string
		count uint64
		sum   float64
	}{
		{"request_predicted_ttft_seconds", 1, 0.5},
		{"request_predicted_tpot_seconds", 1, 0.02},
		{"request_ttft_prediction_duration_seconds", 2, 0.060},
		{"request_tpot_prediction_duration_seconds", 2, 0.060},
	} {
		m := oneMetric(t, families, want.name)
		histogram := m.GetHistogram()
		if histogram.GetSampleCount() != want.count || math.Abs(histogram.GetSampleSum()-want.sum) > 1e-9 {
			t.Fatalf("%s has count %d and sum %f", want.name, histogram.GetSampleCount(), histogram.GetSampleSum())
		}
		assertLabel(t, m, "model_name", "incoming")
		assertLabel(t, m, "target_model_name", "target")
	}

	failure := oneMetric(t, families, "request_prediction_failures_total")
	assertLabel(t, failure, "reason", "request_error")
	violation := oneMetric(t, families, "request_slo_violation_total")
	assertLabel(t, violation, "type", "ttft")
	for _, m := range []*dto.Metric{failure, violation} {
		if m.GetCounter().GetValue() != 1 {
			t.Fatalf("expected counter to increment once: %v", m)
		}
	}
}

func TestResponseWithUnavailableMeasurementsAndInvalidSLO(t *testing.T) {
	registry := prometheus.NewRegistry()
	if err := Register(registry); err != nil {
		t.Fatal(err)
	}
	req := &scheduling.InferenceRequest{
		TargetModel: "no-body",
		Headers:     map[string]string{metadata.TTFTSLOHeaderKey: "NaN"},
	}
	ctx := context.Background()
	RecordResponse(ctx, "missing", "handler", req, 500, 0)
	RecordResponse(ctx, "missing", "handler", nil, 100, 100)
	all, err := registry.Gather()
	if err != nil {
		t.Fatal(err)
	}
	actualTTFT := false
	for _, family := range all {
		if family.GetName() != "llm_d_epp_inference_request_metric" {
			continue
		}
		for _, metric := range family.GetMetric() {
			if label(metric, "plugin_name") != "missing" {
				continue
			}
			assertLabel(t, metric, "type", "ttft")
			actualTTFT = metric.GetGauge().GetValue() == .5
		}
	}
	if !actualTTFT {
		t.Fatal("real TTFT was not recorded without an SLO")
	}
}

func oneMetric(t *testing.T, families map[string][]*dto.Metric, name string) *dto.Metric {
	t.Helper()
	metrics := families["llm_d_epp_"+name]
	if len(metrics) != 1 {
		t.Fatalf("wanted one series for %s, got %d", name, len(metrics))
	}
	return metrics[0]
}

func assertLabel(t *testing.T, m *dto.Metric, key, want string) {
	t.Helper()
	if got := label(m, key); got != want {
		t.Fatalf("label %s = %q, want %q", key, got, want)
	}
}

func label(m *dto.Metric, key string) string {
	for _, pair := range m.GetLabel() {
		if pair.GetName() == key {
			return pair.GetValue()
		}
	}
	return ""
}
